"""
MCP (Model Context Protocol) server for lab controller.

Exposes lab resources, power control, health checks, and SBC management
as MCP resources, tools, and prompts for AI assistant integration.

Usage:
    labctl mcp                    # stdio transport (default)
    labctl mcp --http 8080        # streamable HTTP transport on 127.0.0.1:8080
    labctl mcp --http 8080 --host 0.0.0.0
    labctl mcp --http 8080 --host 0.0.0.0 --cert cert.pem --key key.pem

    # Or directly:
    python -m labctl.mcp_server
"""

import errno
import hashlib
import json
import logging
import os
import shlex
import sys
import threading
import time as _time_mod
from contextlib import asynccontextmanager, contextmanager, nullcontext
from contextvars import ContextVar
from datetime import timedelta
from functools import wraps
from typing import TYPE_CHECKING, Annotated, Any, Optional

import anyio
from mcp.server.mcpserver import Context, MCPServer
from mcp.types import CallToolResult, TextContent, ToolAnnotations
from pydantic import Field, StrictBool

from labctl import __version__, build_id, mcp_processes
from labctl.core import audit, timeutil
from labctl.core.manager import LAPSE_NOTICE_SECONDS
from labctl.core.models import ChangeCategory
from labctl.serial.boot_tests import BoardBusyError, BootTests, OutputDirBusyError
from labctl.serial.file_capture import Captures

if TYPE_CHECKING:
    from labctl.core.models import Claim

# All logging must go to stderr (stdout is the JSON-RPC channel for stdio transport)
logging.basicConfig(
    level=logging.WARNING,
    format="%(asctime)s %(name)s [%(levelname)s] %(message)s",
    stream=sys.stderr,
)

logger = logging.getLogger(__name__)


class _StreamWithEnd:
    """A receive stream that calls ``on_end`` when the other side closes,
    or when the wait is cancelled (Ctrl-C: the server is ending)."""

    def __init__(self, stream, on_end):
        self._stream = stream
        self._on_end = on_end

    def __getattr__(self, name):
        return getattr(self._stream, name)

    async def receive(self):
        try:
            return await self._stream.receive()
        except (anyio.EndOfStream, anyio.get_cancelled_exc_class()):
            self._on_end()
            raise

    def __aiter__(self):
        return self

    async def __anext__(self):
        try:
            return await self.receive()
        except anyio.EndOfStream:
            raise StopAsyncIteration from None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc) -> None:
        await self._stream.aclose()


class _LabctlMCPServer(MCPServer):
    """The SDK's server, registering every tool with its claim notices
    (#73, _with_claim_notices): over MCP a tool's result carries them as
    a second content block; calling the tool function directly returns
    its own result unchanged. A tool registered with
    ``structured_output=False`` (sdwire_cat) has no structured copy of its
    result at all."""

    async def run_stdio_async(self) -> None:
        """The SDK's, noticing when the client hangs up: the SDK then
        first waits for the calls still running, and a boot test would
        make all its runs for nobody (D030)."""
        from mcp.server.stdio import stdio_server

        server = self._lowlevel_server
        async with stdio_server() as (read_stream, write_stream):
            await server.run(
                _StreamWithEnd(read_stream, _stop_boot_tests),
                write_stream,
                server.create_initialization_options(),
            )

    def add_tool(self, fn, *args, **kwargs):
        structured = kwargs.get("structured_output") is not False
        return super().add_tool(
            _with_claim_notices(fn, structured=structured), *args, **kwargs
        )

    async def call_tool(self, name, arguments, context=None):
        """A tool call that reports progress while it runs (#134): clients
        drop a call that stays silent too long (Claude Code after 30 min
        on stdio, 5 min over HTTP), while labctl works on. Every tool gets
        it here, also while it waits for the hardware lock. The SDK sends
        nothing when the client didn't ask for progress."""
        if context is None:  # called from Python, not by a client
            return await super().call_tool(name, arguments, context)
        note = _ProgressNote()
        token = _PROGRESS_NOTE.set(note)
        error = None
        try:
            async with anyio.create_task_group() as tasks:
                tasks.start_soon(_send_progress, context, name, note)
                try:
                    return await super().call_tool(name, arguments, context)
                except Exception as e:
                    # Raised below: the group would wrap it.
                    error = e
                finally:
                    tasks.cancel_scope.cancel()
        finally:
            _PROGRESS_NOTE.reset(token)
        raise error


# Seconds between a running call's progress notifications: well inside the
# shortest limit a client is known to have (see call_tool).
PROGRESS_INTERVAL_SECONDS = 15.0


class _ProgressNote:
    """What a running tool call is doing, for its progress messages. Set by
    the tool's worker thread, read by the event loop."""

    def __init__(self):
        self.text = ""
        self.waiting = False  # for the hardware lock


_PROGRESS_NOTE: ContextVar[Optional[_ProgressNote]] = ContextVar(
    "labctl_mcp_progress_note", default=None
)


def _note_progress(text: str) -> None:
    """Say what this tool call is doing in its next progress message."""
    note = _PROGRESS_NOTE.get()
    if note is not None:
        note.text = text


def _note_boot_run(number: int, total: int, run) -> None:
    """boot_test's progress after each run."""
    outcome = "PASS" if run.passed else "FAIL"
    _note_progress(
        f"{number} of {total} runs done, the last one {outcome} "
        f"({run.elapsed_seconds:.1f} s)"
    )


async def _send_progress(context, name: str, note: _ProgressNote) -> None:
    """Report progress every PROGRESS_INTERVAL_SECONDS until cancelled.
    The value is the seconds so far: MCP wants one that only grows."""
    start = _time_mod.monotonic()
    while True:
        await anyio.sleep(PROGRESS_INTERVAL_SECONDS)
        elapsed = round(_time_mod.monotonic() - start, 1)
        doing = (
            "waiting for another labctl call to finish"
            if note.waiting
            else note.text or "running"
        )
        try:
            await context.report_progress(
                elapsed, None, f"{name}: {doing} ({elapsed:.0f} s)"
            )
        except Exception:
            # The client is gone or can't take it; the call goes on.
            logger.debug("Progress of %s not sent", name, exc_info=True)
            return


mcp = _LabctlMCPServer(
    "labctl",
    version=__version__,
    instructions=(
        "Lab Controller MCP server. Provides access to embedded development "
        "lab resources including SBC management, power control, serial ports, "
        "and health monitoring. sbc_list and sbc_info(sbc_name) give the boards' "
        "registered details (IP address, serial port_name, power outlet, SDWire, "
        "relays, claim); everything the resources carry can be read with tools. "
        "Files for the SD card (images, kernels) can't go in tool arguments: "
        "over HTTP, upload them (list_images says how) and pass the bare "
        "name; over stdio, pass a host path inside mcp.allowed_read_paths "
        "(list_images lists the options). "
        "Claims: to keep a board for a whole task, including time spent off "
        'the board\'s tools, claim it with claim_sbc(..., hold="session"), '
        "and release_sbc when done. A tool result about a board you claimed "
        "has a second content block, a JSON object with claim_status "
        "(claim_expires_in), and claim_warnings when a claim of yours is "
        "about to expire or has lapsed: act on those. "
        "Custody: you may modify a board as the task needs. Before "
        "releasing it, leave it functional, record each change with "
        "record_change, and pass summary, functional_state, functional and "
        "a fingerprint to release_sbc. Pass the same custody_id to "
        "claim_sbc across the sessions of one task. claim_sbc reports only "
        "activity labctl recorded since your last claim; changes over SSH "
        "or at the bench are not recorded, so compare the last fingerprint "
        "with the board before relying on what you remember. A claim "
        "refused with nonfunctional_unacknowledged (the board was last "
        "released as not functional and requires an acknowledgement) "
        "succeeds with acknowledge_nonfunctional=true, once you have read "
        "the custody block it returned. "
        "Updates: a server_outdated entry in that second content block means "
        "this server still runs the labctl from before an update: do what it "
        "says before more hardware work."
    ),
)


# ---------------------------------------------------------------------------
# Tool annotations
# ---------------------------------------------------------------------------
#
# Single reviewable classification of every tool. Every hint is explicit:
# the MCP spec defaults destructiveHint and openWorldHint to *true*, so an
# omitted field is not "safe". open_world means the tool touches physical
# hardware (power plugs, SDWire, serial, relays) or the network.
# tests/unit/test_mcp_server.py asserts this table and the registered tools
# match exactly, so a new tool cannot ship without an entry.
#
# name: (title, read_only, destructive, idempotent, open_world)
_TOOL_ANNOTATION_TABLE: dict[str, tuple[str, bool, bool, bool, bool]] = {
    # Power / health
    "power_on": ("Power on SBC", False, False, True, True),
    "power_off": ("Power off SBC", False, True, True, True),
    "power_cycle": ("Power-cycle SBC", False, True, False, True),
    "power_state": ("Read SBC power state", True, False, True, True),
    "lab_status": ("Lab status overview", True, False, True, True),
    "power_read": ("Read SBC power draw", True, False, True, True),
    "power_samples": ("SBC power over a window", True, False, True, False),
    "power_watch": ("Sample SBC power faster", False, False, True, False),
    "run_health_check": ("Run health check", False, False, True, True),
    # SBC / port / device inventory (database only)
    "sbc_list": ("List SBCs", True, False, True, False),
    "sbc_info": ("SBC details", True, False, True, False),
    "serial_device_list": ("List serial devices", True, False, True, False),
    "add_sbc": ("Add SBC", False, False, False, False),
    "remove_sbc": ("Remove SBC", False, True, True, False),
    "update_sbc": ("Update SBC", False, False, True, False),
    "assign_serial_port": ("Assign serial port", False, False, True, False),
    "assign_power_plug": ("Assign power plug", False, False, True, False),
    "set_network_address": ("Set network address", False, False, True, False),
    "remove_serial_port": ("Remove serial port", False, True, True, False),
    "remove_network_address": ("Remove network address", False, True, True, False),
    "remove_power_plug": ("Remove power plug", False, True, True, False),
    "add_serial_device": ("Add serial device", False, False, False, False),
    "remove_serial_device": ("Remove serial device", False, True, True, False),
    # SDWire inventory
    "sdwire_list": ("List SDWire devices", True, False, True, False),
    "sdwire_add": ("Add SDWire device", False, False, False, False),
    "sdwire_remove": ("Remove SDWire device", False, True, True, False),
    "sdwire_assign": ("Assign SDWire to SBC", False, False, True, False),
    "sdwire_unassign": ("Unassign SDWire", False, True, True, False),
    # Discovery (USB scans)
    "sdwire_discover": ("Discover SDWire devices", True, False, True, True),
    "serial_discover": ("Discover USB-serial adapters", True, False, True, True),
    # SD card mux / contents. sdwire_ls/cat/hash/info are read-only by
    # construction (_sdwire_read_access): a card already on the host is read
    # in place and left there; a card on the DUT is switched to host and back
    # only when the board is known to be OFF, otherwise they refuse.
    "sdwire_to_dut": ("Switch SD card to DUT", False, False, True, True),
    "sdwire_to_host": ("Switch SD card to host", False, True, True, True),
    "sdwire_update": ("Update files on SD card", False, True, False, True),
    "sdwire_ls": ("List SD card directory", True, False, True, True),
    "sdwire_cat": ("Read file from SD card", True, False, True, True),
    "sdwire_hash": ("Hash file on SD card", True, False, True, True),
    "sdwire_info": ("SD card partition info", True, False, True, True),
    "flash_image": ("Flash image to SD card", False, True, False, True),
    # Serial console
    "serial_capture": ("Capture serial output", True, False, True, True),
    # They write a host file, and to no board.
    "serial_capture_start": ("Start capture to file", False, False, False, True),
    "serial_capture_stop": ("Stop capture to file", False, False, True, False),
    "serial_capture_status": ("Capture to file status", True, False, True, False),
    "serial_send": ("Send to serial console", False, True, False, True),
    "boot_test_status": ("Boot test status", True, False, True, False),
    "boot_test_stop": ("Stop a boot test", False, False, True, False),
    "boot_test": ("Run boot reliability test", False, True, False, True),
    # Claims (database only)
    "claim_sbc": ("Claim SBC", False, False, False, False),
    "release_sbc": ("Release own SBC claim", False, False, True, False),
    # Append-only: each call stores one more declared change (#86).
    "record_change": ("Record change to claimed SBC", False, False, False, False),
    "renew_sbc_claim": ("Renew SBC claim", False, False, False, False),
    "list_claims": ("List claims", True, False, True, False),
    "get_claim": ("Get claim", True, False, True, False),
    "get_custody": ("Get custody", True, False, True, False),
    "claim_history": ("Claim history", True, False, True, False),
    "claim_metrics": ("Claim statistics", True, False, True, False),
    "activity_list": ("Recent activity", True, False, True, False),
    "request_sbc_release": ("Request claim release", False, False, False, False),
    "force_release_sbc": ("Force-release SBC claim", False, True, True, False),
    # Actuators. actuator_probe only records last_probe_* bookkeeping.
    "actuator_list": ("List actuators", True, False, True, False),
    "actuator_probe": ("Probe actuator", True, False, True, True),
    "actuator_add": ("Add actuator", False, False, False, False),
    "actuator_remove": ("Remove actuator", False, True, True, False),
    "actuator_set": ("Set actuator channel (raw)", False, True, True, True),
    # Bindings. Binding purposes are free-form (power_button, reset, ...), so
    # the verbs are conservatively destructive.
    "bind": ("Bind actuator channel", False, False, False, False),
    "unbind": ("Remove binding", False, True, True, False),
    "bindings_list": ("List bindings", True, False, True, False),
    "actuate": ("Assert latch binding", False, True, True, True),
    "release": ("Release latch binding", False, True, True, True),
    "press": ("Pulse momentary binding", False, True, False, True),
    "actuation_status": ("Binding actuation status", True, False, True, False),
    # Uploaded images (mcp.upload_dir; uploads are PUT /images/<name>)
    "list_images": ("List uploaded images", True, False, True, False),
    "delete_image": ("Delete uploaded image", False, True, True, False),
    # Recovery composites (power transitions)
    "enter_recovery": ("Enter recovery mode", False, True, False, True),
    "exit_recovery": ("Exit recovery mode", False, True, False, True),
}

TOOL_ANNOTATIONS: dict[str, ToolAnnotations] = {
    name: ToolAnnotations(
        title=title,
        read_only_hint=read_only,
        destructive_hint=destructive,
        idempotent_hint=idempotent,
        open_world_hint=open_world,
    )
    for name, (
        title,
        read_only,
        destructive,
        idempotent,
        open_world,
    ) in _TOOL_ANNOTATION_TABLE.items()
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _get_manager():
    """Get a ResourceManager instance.

    A database labctl refuses (a newer schema, or a migration development
    code may not do, #112) is a ResourceError: the SDK hands an anticipated
    error's message to the client, from a tool or a resource, and logs it
    without a traceback; any other exception reaches the client only as
    "Error executing tool <name>"."""
    from mcp.server.mcpserver.exceptions import ResourceError

    from labctl.core.config import load_config
    from labctl.core.database import DatabaseRefusedError
    from labctl.core.manager import get_manager

    config = load_config()
    try:
        return get_manager(
            config.database_path,
            timeout_seconds=config.database.timeout_seconds,
            base_tcp_port=config.serial.base_tcp_port,
        )
    except DatabaseRefusedError as e:
        raise ResourceError(str(e)) from e


def _fresh_config():
    """Re-read the startup config file (not the snapshot): for API keys,
    so revocation is immediate and a broken file means no users."""
    from labctl.core.config import load_config

    return load_config(fresh=True)


def _get_config():
    """The config for this call: once run_server has started, the startup
    snapshot (labctl.core.config.snapshot_config)."""
    from labctl.core.config import load_config

    return load_config()


def _resolve_host_path(path: str, access: str) -> tuple[str | None, str | None]:
    """Check a host filesystem path an MCP tool wants to use (D012).

    ``access`` is "read" or "write"; the matching allowlist is
    ``mcp.allowed_read_paths`` / ``mcp.allowed_write_paths``. Returns
    ``(resolved_path, None)`` or ``(None, "Error: ...")``.

    Deny-all when the allowlist is empty. The path must be absolute; it is
    resolved with ``realpath`` (symlinks and ``..``) *before* the prefix
    check, so neither can escape an allowed directory. Callers should use
    the returned resolved path from then on.
    """
    mcp_cfg = _get_config().mcp
    roots = (
        mcp_cfg.allowed_read_paths if access == "read" else mcp_cfg.allowed_write_paths
    )
    key = f"mcp.allowed_{access}_paths"
    if not roots:
        return None, (
            f"Error: host file {access} access over MCP is disabled. "
            f"Add the directory to {key} in config.yaml."
        )
    if "\0" in path:
        # realpath() raises ValueError on an embedded NUL; refuse cleanly.
        return None, "Error: host path contains a NUL byte"
    if not os.path.isabs(path):
        return None, f"Error: host path must be absolute: {path!r}"
    resolved = os.path.realpath(path)
    for root in roots:
        root_resolved = os.path.realpath(root)
        if os.path.commonpath([resolved, root_resolved]) == root_resolved:
            return resolved, None
    # Don't echo `resolved`: realpath follows symlinks anywhere on the host,
    # so repeating it would let a client map symlink targets (e.g. under
    # /proc or home directories) that the allowlist is meant to hide.
    return None, (
        f"Error: {path!r} is outside {key} (symlinks and '..' are "
        f"resolved before checking): {', '.join(roots)}"
    )


def _host_open_error(path: str, e: OSError) -> str:
    """User-facing message for a failed safe open of a checked host path."""
    if e.errno == errno.EINVAL:
        return f"Error: not a regular file: {path!r}"
    if e.errno == errno.ENOENT:
        return f"Error: file not found: {path!r}"
    if e.errno in (errno.EACCES, errno.EPERM):
        return f"Error: permission denied: {path!r}"
    # ELOOP/ENOTDIR: a symlink appeared on the path after the check.
    return (
        f"Error: could not open {path!r} safely (it may have changed "
        f"since it was checked): {e.strerror or e}"
    )


def _image_name_to_path(path: str) -> tuple[str | None, str | None]:
    """A bare name (no "/") is an image in mcp.upload_dir (D014): return
    its path there. Other paths are returned unchanged."""
    from labctl.core.images import name_error

    if "/" in path:
        return path, None
    upload_dir = _get_config().mcp.upload_dir
    if not upload_dir:
        return None, (
            f"Error: {path!r} is not an absolute path, and bare image names "
            "need mcp.upload_dir to be set"
        )
    err = name_error(path)
    if err:
        return None, f"Error: {err}"
    return os.path.join(upload_dir, path), None


def _in_upload_dir(resolved: str) -> bool:
    """Whether resolved host path ``resolved`` is in mcp.upload_dir."""
    upload_dir = _get_config().mcp.upload_dir
    if not upload_dir:
        return False
    root = os.path.realpath(upload_dir)
    return os.path.commonpath([resolved, root]) == root


def _open_host_read(path: str) -> tuple[int | None, str | None]:
    """Check ``path`` against mcp.allowed_read_paths and open it, no symlinks.

    A bare name (no "/") means that image in mcp.upload_dir.

    Returns ``(fd, None)`` or ``(None, "Error: ...")``. The file is opened
    at check time (``safe_open``: every component O_NOFOLLOW on the
    resolved path) and callers read from the descriptor, so a symlink
    swapped in afterwards can't redirect the read. Caller closes the fd.
    """
    from labctl.core.safe_open import open_file_nofollow

    path, err = _image_name_to_path(path)
    if err:
        return None, err
    resolved, err = _resolve_host_path(path, "read")
    if err:
        return None, err
    if os.path.basename(resolved).startswith(".") and (
        _in_upload_dir(resolved) or _is_upload_dir_path(os.path.dirname(resolved))
    ):
        # Uploads in progress (.upload-*): unfinished and unverified. Also
        # under another name for upload_dir (bind mount, case alias).
        return None, f"Error: {path!r} is not an image (dot files in mcp.upload_dir)"
    try:
        # Refuses non-regular files (e.g. a planted FIFO) without blocking.
        fd = open_file_nofollow(resolved, os.O_RDONLY)
    except OSError as e:
        return None, _host_open_error(path, e)
    return fd, None


def _open_host_write_dir(path: str) -> tuple[int | None, str | None, str | None]:
    """Check ``path`` against mcp.allowed_write_paths; open/create it safely.

    Returns ``(dir_fd, resolved, None)`` or ``(None, None, "Error: ...")``.
    Files must then be created relative to ``dir_fd``. Caller closes it.
    """
    from labctl.core.safe_open import open_dir_nofollow

    resolved, err = _resolve_host_path(path, "write")
    if err:
        return None, None, err
    refused = (
        None,
        None,
        f"Error: {path!r} is inside mcp.upload_dir; tools don't write there",
    )
    if _in_upload_dir(resolved):
        # Run files would overwrite (truncate) uploaded images in place.
        return refused
    try:
        fd = open_dir_nofollow(resolved, create=True)
    except OSError as e:
        if e.errno == errno.ENOTDIR:
            # Missing directories are created, so this is a file in the way
            # (the path was resolved, so a symlink here appeared since).
            return (
                None,
                None,
                (
                    f"Error: not a directory: {path!r} (a file is in the way, "
                    "or the path changed since it was checked)"
                ),
            )
        return None, None, _host_open_error(path, e)
    # The same directory under another name (a bind mount, letter case on
    # a case-insensitive file system) passes the path check above.
    if _is_upload_dir_stat(os.fstat(fd)):
        os.close(fd)
        return refused
    return fd, resolved, None


def _is_upload_dir_stat(st: os.stat_result) -> bool:
    """Whether the directory ``st`` describes is mcp.upload_dir itself,
    whatever name reached it."""
    upload_dir = _get_config().mcp.upload_dir
    if not upload_dir:
        return False
    try:
        upload = os.stat(upload_dir)
    except OSError:
        return False
    return (st.st_dev, st.st_ino) == (upload.st_dev, upload.st_ino)


def _is_upload_dir_path(path: str) -> bool:
    try:
        return _is_upload_dir_stat(os.stat(path))
    except OSError:
        return False


def _open_copy_sources(
    specs: list[str],
) -> tuple[list[tuple[int, str]], list[str], str | None]:
    """Check and open the host *source* side of "source:dest" copy specs.

    Returns ``(pairs, names, error)``: ``pairs`` are (open fd, dest), read
    from directly so the checked file is what's copied; ``names`` are the
    file names the caller gave, so a symlinked source copied into a
    directory keeps the caller's name (``update_files(source_names=...)``).
    Specs without ":" are skipped (callers report them); ``dest`` is a path
    on the SD card, not on the host, so it isn't checked. On error, any
    descriptors already opened are closed. Caller closes the rest
    (``_close_fds``).
    """
    pairs, names = [], []
    for spec in specs:
        if ":" not in spec:
            continue
        src, dest = spec.split(":", 1)
        fd, err = _open_host_read(src)
        if err:
            _close_fds(pairs)
            return [], [], err
        pairs.append((fd, dest))
        names.append(os.path.basename(src))
    return pairs, names, None


def _close_fds(pairs: list[tuple[int, str]]) -> None:
    for fd, _ in pairs:
        try:
            os.close(fd)
        except OSError:
            pass


def _sbc_to_dict(sbc) -> dict:
    """Convert an SBC model to a JSON-serializable dict."""
    return sbc.to_dict(include_ids=False)


def _sbc_details(manager, sbc) -> dict:
    """_sbc_to_dict plus what sbc_info adds (#103, D039):
    each port's ``port_name``, when each address was set, relay bindings
    and the claim. Every section is present, empty when nothing is
    registered (lab://sbcs/{sbc_name} omits those). Reads the database
    only."""
    data = _sbc_to_dict(sbc)
    data.setdefault("serial_ports", [])
    data.setdefault("network_addresses", [])
    data.setdefault("power_plug", None)
    data.setdefault("sdwire", None)
    # _sbc_to_dict lists both in the model's order.
    for entry, port in zip(data["serial_ports"], sbc.serial_ports):
        entry["port_name"] = _port_name(manager, sbc, port)
    for entry, addr in zip(data["network_addresses"], sbc.network_addresses):
        entry["source"] = "registered"  # labctl has no other: it never probes
        entry["registered_at"] = timeutil.db_iso(addr.created_at)
        entry["last_set_at"] = timeutil.db_iso(
            manager.network_address_last_set(addr, sbc.name)
        )
    data["bindings"] = [
        _binding_to_dict(b) for b in manager.list_bindings(sbc_id=sbc.id)
    ]
    claim = manager.get_active_claim(sbc.name)
    data["claimed"] = claim is not None
    data["claim"] = claim.to_dict() if claim else None
    return data


def _port_name(manager, sbc, port) -> str | None:
    """The name serial_capture and serial_send take for ``port``: its
    alias, or the board's name for a console without one. None when no
    name reaches it (another port without an alias, or a board's name
    that is some other port's alias)."""
    from labctl.serial.capture import resolve_port

    try:
        found = resolve_port(manager, port.alias or sbc.name)
    except ValueError:
        return None
    return (port.alias or sbc.name) if found.id == port.id else None


# --- Session identity ---
#
# stdio: one process = one session. Over authenticated HTTP each user is
# its own claimant (`<process id>:<username>`, and the claim records the
# username as its owner, so the user's other sessions and a restarted
# server count as the same claimant); unauthenticated HTTP clients share
# the process identity. The claim sweep still sees the process id at the
# front. run_server() switches the prefix and kind to mcp-http.

_SERVER_START_EPOCH = int(_time_mod.time())
_SESSION_ID = f"mcp-stdio:{os.getpid()}-{_SERVER_START_EPOCH}"
_SESSION_KIND = "mcp-stdio"
# Names set with agent_name, kept for later calls. Over stdio the process
# is one client, so one name. Over HTTP only per authenticated user: an
# unauthenticated HTTP server serves many clients, so a name is used for
# the call that gives it and never remembered (it would name every
# other client's claims and releases too).
_AGENT_NAME: str | None = None  # stdio only
_USER_AGENT_NAMES: dict[str, str] = {}  # authenticated HTTP, per user
# The stdio client's process (our parent), set by run_server: once we are
# re-parented the client is gone, so its session claims aren't kept (#73).
_PARENT_PID: int | None = None


def _set_transport(transport: str) -> None:
    global _SESSION_ID, _SESSION_KIND
    _SESSION_KIND = "mcp-http" if transport == "http" else "mcp-stdio"
    _SESSION_ID = f"{_SESSION_KIND}:{os.getpid()}-{_SERVER_START_EPOCH}"


def _get_session_id() -> str:
    user = _authenticated_user()
    return f"{_SESSION_ID}:{user}" if user else _SESSION_ID


# --- Custody identity (#84 §1) ---
#
# Custody (who held a board, and what was done to it since your release)
# is keyed by a custody identity, not by the claim session: the claim
# session decides claim rights, the custody identity only what custody
# reports. A caller may name its own (claim_sbc's custody_id); otherwise
# it is _default_custody_id's.

# The streamable-HTTP transport's session header. The SDK issues its value
# (a random uuid) to each client session at initialize, refuses a request
# that presents an unknown one, and binds it to the authenticated user
# (streamable_http_manager), so a client can't take another's.
_TRANSPORT_SESSION_HEADER = "mcp-session-id"


def _transport_session_id(ctx: Context | None) -> str | None:
    """This call's streamable-HTTP transport session (the
    ``mcp-session-id`` header), or None: over stdio, for a direct call of
    the tool function (no ``ctx``), and for a request without one."""
    if ctx is None:
        return None
    try:
        headers = ctx.headers
    except ValueError:  # a Context outside a request
        return None
    if not headers:
        return None
    value = headers.get(_TRANSPORT_SESSION_HEADER)  # case-insensitive
    if not isinstance(value, str):
        return None
    return value.strip() or None


def _default_custody_id(ctx: Context | None = None) -> str:
    """The caller's custody identity when it names none (#84 §1).

    - stdio: the session ID. One server process serves one client.
    - HTTP: ``<session ID>#<digest>``, the digest being the first 16 hex
      digits of the SHA-256 of the transport session (the
      ``mcp-session-id`` header). The claim session ID is per server
      process and user (D015), so two MCP sessions under one API key
      share it and are one claimant. They are different agents, though,
      and custody must tell them apart: each sees the other's work as
      activity. The transport session itself is the client's credential
      for its session, so it is never shown (custody IDs are listed by
      list_claims and the REST API); a digest tells sessions apart as
      well. Without a transport session (a request without the header),
      the session ID.

    A client that reconnects gets a new transport session, and so a new
    custody identity: it sees its own earlier work as activity, the safe
    direction. An agent that wants continuity across sessions passes the
    same ``custody_id`` each time.

    claim_sbc and get_custody both use it, so a bare get_custody reports
    for the identity a bare claim_sbc records (and, after a claim_sbc on
    the board that named one, for that custody_id: see
    _custody_identity).
    """
    from labctl.core.models import normalize_custody_key

    # In the form a claim stores it (normalize_custody_key), so comparing
    # it with a claim's custody_id (_is_callers_own_claim) works for a
    # username with a character the store escapes.
    session_id = normalize_custody_key(_get_session_id())
    transport = _transport_session_id(ctx)
    if not transport:
        return session_id
    digest = hashlib.sha256(transport.encode("utf-8", "replace")).hexdigest()
    return f"{session_id}#{digest[:16]}"


# The custody identity each caller's last successful claim_sbc on a board
# reported for, so that a bare get_custody on that board reports for it
# too (#84 §5). Keyed by (the caller's default custody identity, the
# board): stdio, the process; HTTP, the session ID and the client's
# transport session. A claim on one board never changes another board's.
# Not kept for a caller that can't be told apart from others
# (unauthenticated HTTP without a transport session), as _AGENT_NAME
# isn't. Tool calls run on worker threads, hence the lock; the oldest
# entries go past the cap.
_GIVEN_CUSTODY_IDS: dict[tuple[str, str], str] = {}
_GIVEN_CUSTODY_IDS_LOCK = threading.Lock()
_GIVEN_CUSTODY_IDS_MAX = 1024


def _custody_memory_key(ctx: Context | None, sbc_name: str) -> tuple[str, str] | None:
    """Where the caller's custody_id for ``sbc_name`` is kept, or None
    (not kept)."""
    if (
        _SESSION_KIND == "mcp-http"
        and _transport_session_id(ctx) is None
        and not _authenticated_user()
    ):
        return None
    return _default_custody_id(ctx), sbc_name


def _remember_custody_id(
    ctx: Context | None, sbc_name: str, custody_id: str | None
) -> None:
    """Keep the custody_id the caller last used on ``sbc_name`` (on this
    connection), from a claim_sbc that claimed or found the claim already
    held; None forgets it."""
    key = _custody_memory_key(ctx, sbc_name)
    if key is None:
        return
    with _GIVEN_CUSTODY_IDS_LOCK:
        _GIVEN_CUSTODY_IDS.pop(key, None)
        if custody_id:
            _GIVEN_CUSTODY_IDS[key] = custody_id
            while len(_GIVEN_CUSTODY_IDS) > _GIVEN_CUSTODY_IDS_MAX:
                del _GIVEN_CUSTODY_IDS[next(iter(_GIVEN_CUSTODY_IDS))]


def _given_custody_id(ctx: Context | None, sbc_name: str) -> str | None:
    """The custody_id kept for the caller on ``sbc_name``
    (_remember_custody_id), if any."""
    key = _custody_memory_key(ctx, sbc_name)
    if key is None:
        return None
    with _GIVEN_CUSTODY_IDS_LOCK:
        return _GIVEN_CUSTODY_IDS.get(key)


_NOT_LOOKED_UP = object()


def _custody_identity(
    sbc_name: str,
    ctx: Context | None = None,
    *,
    custody_id: str | None = None,
    claim: Any = _NOT_LOOKED_UP,
) -> str:
    """The caller's custody identity on ``sbc_name`` (#84 §1, §5): the one
    rule claim_sbc's custody block and get_custody's default both follow.

    1. The board's open claim, when it is the caller's own
       (_is_callers_own_claim): that claim's custody_id. Your own claim
       is never another holder to you, whatever custody_id you pass.
    2. Else the ``custody_id`` given in this call (claim_sbc only).
    3. Else the custody_id the caller last used on the board
       (_remember_custody_id), which a bare claim_sbc keeps.
    4. Else _default_custody_id.

    ``claim`` is the board's open claim when the caller has it (claim_sbc
    does); otherwise it is looked up.
    """
    return _custody_identity_and_note(
        sbc_name, ctx, custody_id=custody_id, claim=claim
    )[0]


def _custody_identity_and_note(
    sbc_name: str,
    ctx: Context | None = None,
    *,
    custody_id: str | None = None,
    claim: Any = _NOT_LOOKED_UP,
) -> tuple[str, str | None]:
    """_custody_identity, and the note about a ``custody_id`` the held
    claim didn't take (labctl.core.custody.custody_identity)."""
    from labctl.core.custody import custody_identity

    if claim is _NOT_LOOKED_UP:
        try:
            claim = _get_manager().get_open_claim(sbc_name)
        except Exception:  # an unknown board: get_custody reports it
            claim = None
    own = claim is not None and _is_callers_own_claim(claim, ctx)
    fallback = _given_custody_id(ctx, sbc_name) or _default_custody_id(ctx)
    return custody_identity(claim, own, custody_id or None, fallback)


def _custody_block(sbc_name: str, identity: str, **kwargs: Any) -> dict:
    """get_custody for a claim result. The claim is already made: if the
    custody lookup fails, the result still reports it, with ``custody``
    saying why there is no block instead of failing the call."""
    from labctl.core.models import UnknownSBCError

    try:
        return _get_manager().get_custody(
            sbc_name, identity, retention_days=_custody_retention_days(), **kwargs
        )
    except UnknownSBCError as exc:
        return {"error": "unknown_sbc", "message": str(exc)}
    except Exception as exc:  # the claim stands; say why custody is missing
        logger.warning("Custody of '%s' unavailable", sbc_name, exc_info=True)
        return {"error": "custody_unavailable", "message": str(exc)}


def _is_callers_own_claim(claim: "Claim", ctx: Context | None) -> bool:
    """True when ``claim`` was made by this very caller, not by another
    session of the same user (D015): over stdio, by this process's
    session; over HTTP, also by this client connection, whose claim
    carries its default custody identity or the custody_id it gave.

    Over HTTP a claim of the same user left by a server process that has
    exited counts too, once this connection adopted it
    (_adopt_claim, D025): adopting keeps the claim's custody_id as the one
    this connection gave."""
    if not claim.custody_id:
        return False
    if claim.session_id != _get_session_id() and not _left_by_ended_server(claim):
        return False
    if _SESSION_KIND != "mcp-http":
        return True
    return claim.custody_id in (
        _default_custody_id(ctx),
        _given_custody_id(ctx, claim.sbc_name or ""),
    )


def _left_by_ended_server(claim: "Claim") -> bool:
    """Whether ``claim`` is this authenticated user's, made over MCP HTTP
    through a server process that has exited (a restart leaves claims
    open, D013, D016). No connection to that process is left, so the claim
    is no live session's. One made through another server still running
    isn't."""
    user = _authenticated_user()
    return (
        _SESSION_KIND == "mcp-http"
        and claim.session_kind == "mcp-http"
        and bool(user)
        and claim.owner == user
        and claim.session_id != _get_session_id()
        and _get_manager().session_server_gone(claim.session_id)
    )


# Claims left by an ended server process and adopted since (D025): the
# claim's id, and the default custody identity of the connection that
# adopted it. The first one keeps it: a second connection of the user is
# another session (D015). The oldest entries go past the cap.
_ADOPTED_CLAIMS: dict[int, str] = {}
_ADOPTED_CLAIMS_MAX = 1024
# The agent_name each HTTP connection last gave claim_sbc, on any board, by
# its default custody identity: who it says it is, when it adopts a claim.
# (_USER_AGENT_NAMES is per user, so shared by the user's connections.)
_CONNECTION_AGENT_NAMES: dict[str, str] = {}


def _remember_connection_name(ctx: Context | None, agent_name: str) -> None:
    """Keep the agent_name this HTTP connection gave (the newest
    _ADOPTED_CLAIMS_MAX connections)."""
    if _SESSION_KIND != "mcp-http" or not _authenticated_user():
        return
    me = _default_custody_id(ctx)
    with _GIVEN_CUSTODY_IDS_LOCK:
        _CONNECTION_AGENT_NAMES.pop(me, None)
        _CONNECTION_AGENT_NAMES[me] = agent_name
        while len(_CONNECTION_AGENT_NAMES) > _ADOPTED_CLAIMS_MAX:
            del _CONNECTION_AGENT_NAMES[next(iter(_CONNECTION_AGENT_NAMES))]


def _adopt_claim(
    ctx: Context | None, claim: "Claim", *, custody_id: str | None = None
) -> None:
    """Make ``claim``, which the caller just renewed (claim_sbc,
    renew_sbc_claim), this connection's own when an ended server process
    left it (_left_by_ended_server): after a restart the same agent comes
    back on a new connection, and its claim must not be another holder to
    it (#101, D025).

    labctl can't see which of the user's connections made the claim, so
    the first to renew it is taken to be it, unless what it says names
    someone else: another ``custody_id`` (given now, or kept for the
    board) or another ``agent_name`` (the last this connection gave, on any
    board) than the claim's. Not adopted, the
    claim stays another session's of the same user (D015): the caller sees
    it as another holder, the safe direction.
    """
    if not claim.custody_id or not _left_by_ended_server(claim):
        return
    sbc_name = claim.sbc_name or ""
    named = custody_id or _given_custody_id(ctx, sbc_name)
    if named:
        if named != claim.custody_id:
            return
    me = _default_custody_id(ctx)
    with _GIVEN_CUSTODY_IDS_LOCK:
        agent_name = _CONNECTION_AGENT_NAMES.get(me, "")
        if not named and agent_name and agent_name != claim.agent_name:
            return
        if _ADOPTED_CLAIMS.setdefault(claim.id, me) != me and not named:
            return
        while len(_ADOPTED_CLAIMS) > _ADOPTED_CLAIMS_MAX:
            del _ADOPTED_CLAIMS[next(iter(_ADOPTED_CLAIMS))]
    _remember_custody_id(ctx, sbc_name, claim.custody_id)


def _custody_retention_days() -> int:
    """How long released claims are kept (get_custody's retention_days)."""
    return _get_config().claims.auto_prune_released_after_days


def _given_agent_name() -> str | None:
    """The agent name this caller gave earlier (claim_sbc agent_name), for
    the activity stream; unlike _remembered_agent_name, never the bare
    username, which the session ID already carries."""
    user = _authenticated_user()
    if user:
        return _USER_AGENT_NAMES.get(user)
    return _AGENT_NAME if _SESSION_KIND == "mcp-stdio" else None


def _remembered_agent_name() -> str | None:
    """A name set earlier by this caller, else the authenticated user's
    name. None for unauthenticated HTTP without one."""
    return _given_agent_name() or _authenticated_user()


def _get_agent_name(call_name: str | None = None) -> str:
    """The name to record: this call's agent_name, else the caller's
    remembered or authenticated name, else an ``unnamed-...`` placeholder."""
    return call_name or _remembered_agent_name() or f"unnamed-{_SESSION_ID[:16]}"


def _has_agent_name(call_name: str | None = None) -> bool:
    """True when claims would record a real name (not the placeholder)."""
    return bool(call_name or _remembered_agent_name())


def _set_agent_name(name: str) -> None:
    """Remember ``name`` for this caller's later calls (not over
    unauthenticated HTTP, whose clients can't be told apart)."""
    from labctl.core import audit

    global _AGENT_NAME
    audit.set_agent(name)  # this call's own events (the claim) carry it
    user = _authenticated_user()
    if user:
        _USER_AGENT_NAMES[user] = name
    elif _SESSION_KIND == "mcp-stdio":
        _AGENT_NAME = name


# --- Claim enforcement helper ---


def _caller_is_operator() -> bool:
    """Operators may force-release other users' claims (D013). Over
    authenticated HTTP that is the user's ``role`` (carried in the access
    token's scopes by _ApiKeyVerifier); without auth there is one shared
    identity, which is an operator."""
    from mcp.server.auth.middleware.auth_context import get_access_token

    from labctl.core.config import ROLE_OPERATOR

    token = get_access_token()
    return token is None or ROLE_OPERATOR in (token.scopes or [])


def _caller_actor():
    from labctl.core.models import ClaimActor

    return ClaimActor(
        session_id=_get_session_id(),
        owner=_authenticated_user(),
        operator=_caller_is_operator(),
    )


def _claimed_error(sbc_name: str, claim) -> str:
    """``sbc_claimed`` for ``sbc_name``; ``claim`` may be on another board
    that shares its hardware (plug, SDWire, console, relay). Every caller
    refuses the call with it, so the refusal is recorded here (#60)."""
    _record_refusal(_get_manager(), sbc_name, "claimed", claim)
    holder_board = claim.sbc_name or sbc_name
    if claim.is_active:
        hints = [
            "Wait for claim to expire or be released",
            "Request early release with request_sbc_release",
        ]
        if _caller_is_operator():
            hints.append("Operator override with force_release_sbc")
    else:
        # Past its deadline: release requests and force-release only act
        # on active claims, so the only way is to wait out the grace.
        hints = ["Retry claim_sbc once the grace period ends"]
    # claim.to_dict() carries time_remaining_seconds for the caller.
    shared = (
        f" (it shares hardware with '{sbc_name}')" if holder_board != sbc_name else ""
    )
    if claim.is_active:
        until = f"until {timeutil.iso(claim.expires_at)}"
    else:
        # Past its deadline but inside the grace period.
        until = (
            f"(expired at {timeutil.iso(claim.expires_at)}; it can be claimed "
            f"once its {_get_config().claims.grace_period_seconds}s grace "
            "period ends)"
        )
    return json.dumps(
        {
            "error": "sbc_claimed",
            "sbc_name": holder_board,
            "message": (
                f"SBC '{holder_board}' is claimed by "
                f"'{claim.agent_name}' {until}{shared}"
            ),
            "claim": claim.to_dict(),
            "hints": hints,
        }
    )


def _check_claim(manager, sbc_name: str, mutating: bool = True, **how) -> str | None:
    """:func:`_check_claim_only`; a call that acts on the board is also
    refused while a boot test of this server has the board (D030)."""
    err = _check_claim_only(manager, sbc_name, mutating, **how)
    if err or not mutating:
        return err
    if _CURRENT_TOOL.get() == "serial_capture_start":
        return None  # it only listens, beside the test
    test = _boot_test_on(manager, sbc_name)
    return _board_busy(test, how.get("for_sbc") or sbc_name) if test else None


def _boot_test_on(manager, sbc_name: str):
    """The running boot test that has this board to itself, or None."""
    if not any(t.running for t in _BOOT_TESTS.all()):
        return None
    sbc = manager.get_sbc_by_name(sbc_name)
    return _BOOT_TESTS.running_on(sbc.id) if sbc is not None else None


# The boot tests of this process (#137, D030).
_BOOT_TESTS = BootTests()


def _board_busy(test, sbc_name: str) -> str:
    why = "" if test.sbc_name == sbc_name else f", whose hardware '{sbc_name}' shares"
    return json.dumps(
        {
            "error": "board_busy",
            "sbc_name": sbc_name,
            "test_id": test.id,
            "message": f"Boot test {test.id} is running on '{test.sbc_name}'{why}. "
            "Nothing was done.",
            "hints": [
                f"boot_test_status('{test.id}', wait_seconds=60) follows it",
                f"boot_test_stop('{test.id}') ends it before its next power cycle",
            ],
        }
    )


def _check_claim_only(
    manager,
    sbc_name: str,
    mutating: bool = True,
    *,
    direct: bool = True,
    shared: bool = True,
    for_sbc: str | None = None,
) -> str | None:
    """Check claim state for an SBC-targeting tool call.

    - The caller's own claim (this session, or the same authenticated
      user from any session) → heartbeat + return None (proceed).
    - Someone else's claim + mutating → structured JSON error string,
      also when it is on a board sharing hardware with this one.
    - No claim → proceed, unless ``claims.require_claim`` is on and the
      call is mutating (structured ``claim_required`` error).
    - Read-only calls never refuse.

    ``direct=False`` is for boards a call affects only through shared
    hardware: only someone else's claim on that board refuses.
    ``for_sbc`` names the board the call is about, when that isn't
    ``sbc_name`` (a board sharing its hardware), for the error message.
    ``shared=False`` is for calls that only change this board's own
    records (configuration), which don't touch hardware it shares with
    another board, so that board's claim doesn't matter.
    """
    config = _get_config()
    if not config.claims.enabled:
        return None

    from labctl.core.models import (
        ClaimConflict,
        ClaimRequiredError,
        UnknownSBCError,
    )

    actor = _caller_actor()
    try:
        if not mutating:
            claim = manager.get_active_claim(sbc_name)
            if claim is not None and actor.holds(claim):
                manager.touch_claim(claim)
            _note_claim_board(sbc_name)
            return None
        manager.check_claim(
            sbc_name,
            actor,
            require_claim=direct and config.claims.require_claim,
            include_shared=direct and shared,
            heartbeat=direct,
        )
        if direct:
            _note_claim_board(sbc_name)
    except UnknownSBCError:
        return None
    except ClaimConflict as exc:
        return _claimed_error(for_sbc or sbc_name, exc.claim)
    except ClaimRequiredError as exc:
        _record_refusal(manager, sbc_name, "claim_required")
        payload = {
            "error": "claim_required",
            "sbc_name": sbc_name,
            "message": str(exc),
            "hints": [f"Claim it first with claim_sbc('{sbc_name}', ...)"],
        }
        if exc.lapsed is not None:
            # Your claim ran out mid-task (#73): say which one.
            payload["lapsed_claim"] = exc.lapsed.to_dict()
            payload["hints"].append(
                f"To keep it for the whole task: claim_sbc('{sbc_name}', "
                'hold="session")'
            )
        return json.dumps(payload)
    return None


def _claim_keepalive(manager, sbc_name: str, **options):
    """A :class:`ClaimKeepalive` for this caller's claim on ``sbc_name``
    (issue #2): heartbeats it while a long call runs, and its checkpoint
    stops a multi-step call once the claim is lost or someone else claims
    the board. Build it in the handler's thread (the caller's identity
    comes from the request), after the call's own claim check passed."""
    from labctl.core.claim_keepalive import ClaimKeepalive

    config = _get_config()
    return ClaimKeepalive(
        manager,
        sbc_name,
        _caller_actor(),
        enabled=config.claims.enabled,
        require_claim=config.claims.require_claim,
        **options,
    )


def _hold_while_writing(err, keepalive, sbc_name: str) -> tuple[str, bool]:
    """For a card write that couldn't be confirmed stopped (#71): what to
    tell the caller, and whether ``keepalive`` was handed over (then the
    caller must not stop it). A claim the caller holds is renewed until
    the writer has exited, so the board doesn't look free mid-write."""
    import threading

    from labctl.sdwire.writer import BUSY

    if getattr(err, "kind", None) == BUSY:
        # Refused: another write is running; nothing of this call started,
        # and the card wasn't switched by it.
        lead = (
            "Nothing was written or switched by this call; another write is "
            "still on the SD card"
        )
    else:
        lead = "The SD card stays on the host"
    if keepalive is not None and keepalive.held:

        def hold() -> None:
            try:
                err.wait_for_writer()
            finally:
                keepalive.stop()

        threading.Thread(
            target=hold, daemon=True, name=f"claim-hold-{sbc_name}"
        ).start()
        return (
            f"{lead}; your claim on '{sbc_name}' is renewed until the write "
            "has ended",
            True,
        )
    return (
        f"{lead}; no claim of yours keeps '{sbc_name}' reserved meanwhile: "
        "claim it so nobody switches the card",
        False,
    )


def _card_held_read_error(err, keepalive, sbc_name: str) -> tuple[str, bool]:
    """A read whose bounded umount was cut short (#71): the card stays on
    the host, since its partition may still be mounted (or the umount
    still running). The error result, and whether ``keepalive`` was
    handed over (then the caller must not stop it)."""
    if err.writer_stopped:
        return (
            _sdwire_read_error(
                "card_left_on_host",
                f"{err}. The SD card stays on the host (its partition may "
                f"still be mounted there); check it, then sdwire_to_dut",
            ),
            False,
        )
    note, handed_over = _hold_while_writing(err, keepalive, sbc_name)
    return _sdwire_read_error("card_left_on_host", f"{err}. {note}"), handed_over


def _left_off_text(sbc_name: str, reason, action: str) -> str:
    """Why a card write didn't reboot the board (``reason`` from
    ClaimKeepalive.checkpoint): the caller's claim was lost, or someone
    has claimed the board or a board sharing its hardware since."""
    from labctl.core.claim_keepalive import LOST

    if getattr(reason, "kind", None) == LOST:
        return f"Not {action}: {reason}; {sbc_name} is left off"
    return f"{sbc_name} is left off (not {action}) because {reason}"


def _check_claims_of(manager, sbc_names, for_sbc: str | None = None) -> str | None:
    """Refuse if someone else claims one of these SBCs (boards a call on
    ``for_sbc`` reaches through shared hardware; require_claim doesn't
    apply)."""
    for name in sorted(n for n in sbc_names if n):
        claim_err = _check_claim(manager, name, direct=False, for_sbc=for_sbc)
        if claim_err:
            return claim_err
    return None


def _check_shared_hardware(manager, sbc_name: str, **hardware) -> str | None:
    """Before wiring hardware to ``sbc_name``, claim-check the boards that
    already have it: otherwise an agent could attach a claimed board's
    plug, SDWire or console to an unclaimed board and drive it from there.
    ``hardware`` is passed to ResourceManager.sbcs_sharing_hardware."""
    others = set(manager.sbcs_sharing_hardware(**hardware)) - {sbc_name}
    return _check_claims_of(manager, others, for_sbc=sbc_name)


def _claim_advisory(manager, sbc_name: str) -> str:
    """Return advisory text about pending release requests, or empty string.

    Called after a tool completes successfully. If the caller holds the
    claim and there are pending release requests, returns a human-readable
    notice the AI agent can act on.
    """
    from labctl.core.models import UnknownSBCError

    try:
        claim = manager.get_active_claim(sbc_name)
    except UnknownSBCError:
        return ""
    if claim is None or not _caller_actor().holds(claim):
        return ""
    if not claim.pending_requests:
        return ""
    lines = ["[claim advisory] Pending release request(s):"]
    for req in claim.pending_requests:
        lines.append(f"  - {req.requested_by}: {req.reason}")
    return "\n".join(lines)


# --- Claim status and warnings in tool results (#73) ---
#
# A claim lapses silently when its holder makes no call on the board for
# its whole duration (work over SSH, analysis on the host), and calls after
# that still succeed on an unclaimed board. So a tool result says how the
# caller's claim on the boards the call was about stands (claim_status:
# claim_expires_in, or that it lapsed), and warns (claim_warnings) about
# the caller's other claims that are about to expire or have lapsed. They
# travel as a second content block (a JSON object), so the tool's own
# output (JSON, a console capture, a file read off the card) is never
# changed. A lapse is news for LAPSE_NOTICE_SECONDS: on every call about
# its board until the board is claimed again, and once (per server
# process) in calls about other boards.

# The boards the current tool call is about (filled by _check_claim and
# _note_claim_board), for its claim status. None outside a tool call
# made over MCP.
_CLAIM_BOARDS: ContextVar[Optional[list]] = ContextVar(
    "labctl_mcp_claim_boards", default=None
)
# Lapsed claims (by ID) already reported in some call's warnings; tool
# calls run on concurrent worker threads, hence the lock.
_REPORTED_LAPSES: set[int] = set()
_REPORTED_LAPSES_LOCK = threading.Lock()
# Warn when a fixed claim has less than this left (or half its duration,
# if shorter, so a short claim doesn't warn on every call).
EXPIRY_WARNING_SECONDS = 600
# Lapses older than LAPSE_NOTICE_SECONDS (labctl.core.manager) aren't
# reported: over HTTP a user's claims from earlier sessions count as
# theirs, and a weeks-old lapse is not news.


def _first_report(claim_id: int) -> bool:
    """True the first time a lapse is reported in this server process."""
    with _REPORTED_LAPSES_LOCK:
        if claim_id in _REPORTED_LAPSES:
            return False
        _REPORTED_LAPSES.add(claim_id)
        return True


def _note_claim_board(sbc_name: str | None) -> None:
    """Report the caller's claim status on ``sbc_name`` in this call's
    result."""
    boards = _CLAIM_BOARDS.get()
    if boards is not None and sbc_name and sbc_name not in boards:
        boards.append(sbc_name)


def _duration_text(seconds: int) -> str:
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds} s"
    if seconds < 3600:
        return f"{seconds // 60} min"
    return f"{seconds // 3600} h {(seconds % 3600) // 60} min"


def _remaining_seconds(claim) -> int:
    """Seconds to a claim's deadline from one clock reading (0 once past
    it): Claim.time_remaining re-reads the clock and is None past the
    deadline, which a claim can reach between two reads."""
    if claim.expires_at is None:
        return 0
    return max(0, int((claim.expires_at - timeutil.now()).total_seconds()))


def _claim_status_entry(claim) -> dict:
    """``claim_status`` for one board: the caller's latest claim on it,
    held or lapsed."""
    if claim.lapsed:
        return {
            "held": False,
            "lapsed": True,
            "claim": claim.to_dict(),
            "warning": _lapse_warning(claim),
        }
    remaining = _remaining_seconds(claim)
    entry = {
        "held": True,
        "hold": claim.hold,
        "claim_expires_in": remaining,
        "expires_at": timeutil.iso(claim.expires_at),
    }
    warning = _expiry_warning(claim, remaining)
    if warning:
        entry["warning"] = warning
    return entry


def _expiry_warning(claim, remaining: int) -> str | None:
    """A warning when the caller's fixed claim is about to expire."""
    if claim.session_held:
        return None  # its session keeps it alive
    if remaining >= min(EXPIRY_WARNING_SECONDS, claim.duration_seconds / 2):
        return None
    return (
        f"Your claim on '{claim.sbc_name}' expires in "
        f"{_duration_text(remaining)} (at {timeutil.iso(claim.expires_at)}) "
        "unless you renew it (renew_sbc_claim) or make a call on the board; "
        f'claim_sbc(..., hold="session") keeps it for this session.'
    )


def _lapse_warning(claim) -> str:
    text = claim.lapse_text()
    return (
        f"{text[0].upper()}{text[1:]}: '{claim.sbc_name}' is no longer "
        "protected from other agents. Claim it again with claim_sbc if you "
        "are still using it."
    )


def _claim_notices(boards: list) -> dict:
    """This call's claim notices: ``claim_status`` for its boards and
    ``claim_warnings``, each only when there is something to say."""
    if not _get_config().claims.enabled:
        return {}
    since = timeutil.now() - timedelta(seconds=LAPSE_NOTICE_SECONDS)
    claims = _get_manager().latest_claims_of(_caller_actor(), since=since)
    status: dict = {}
    warnings: list = []
    by_board = {c.sbc_name: c for c in claims}
    for board in boards:
        claim = by_board.get(board)
        if claim is None or (claim.released_at is not None and not claim.lapsed):
            continue  # never yours, or you released it
        entry = _claim_status_entry(claim)
        status[board] = entry
        if entry.get("warning"):
            warnings.append(entry["warning"])
        if claim.lapsed:
            _first_report(claim.id)  # reported here; not again elsewhere
    for claim in claims:
        if claim.sbc_name in status:
            continue
        if claim.lapsed:
            if _first_report(claim.id):
                warnings.append(_lapse_warning(claim))
        elif claim.released_at is None:
            warning = _expiry_warning(claim, _remaining_seconds(claim))
            if warning:
                warnings.append(warning)
    notices: dict = {}
    if status:
        notices["claim_status"] = status
    if warnings:
        notices["claim_warnings"] = warnings
    return notices


# Whether labctl was reinstalled since this process started (#138, D026).
_BUILD_WATCH = build_id.BuildWatch(build_id.LOADED)


def _outdated_notice() -> str | None:
    """What to tell the agent when this server runs an older build than
    the one installed (#138, D026). Over stdio the client can fix it, by
    starting a new server; over HTTP only a restart of the service can."""
    newer = _BUILD_WATCH.newer_build()
    if newer is None:
        return None
    builds = f"(running {_BUILD_WATCH.loaded}, installed {newer})"
    if _SESSION_KIND == "mcp-http":
        return (
            "labctl was updated, but this MCP HTTP server still runs the "
            f"previous build {builds}. An update normally restarts it within "
            "a minute or so. If this notice stays, reconnecting does not "
            "help: ask the operator to restart it, before more hardware work "
            f"{mcp_processes.RESTART_HTTP}."
        )
    return (
        "labctl was updated since this MCP server started, and it still runs "
        f"the previous build {builds}: fixes since then are missing here. "
        "Finish the step you are in, then release your claims (release_sbc; "
        "they don't carry over to a new server), reconnect labctl (/mcp in "
        "Claude Code) or start a new session, and claim again before more "
        "hardware work."
    )


def _with_claim_notices(fn, structured: bool = True):
    """Register ``fn`` as a tool whose result carries this call's claim
    notices (see above), and ``server_outdated`` when labctl was updated
    under this server (_outdated_notice).

    With notices, the result is the tool's own text
    as the first content block (and the structured ``result``) and the
    notices, a JSON object, as the second, and also in the structured
    result as ``claim_notices`` for clients that read only that (the
    output schema doesn't forbid extra keys). Without, it is unchanged.
    Never fails the call over them.

    ``structured=False`` is for a tool registered without structured
    output: its result is sent once, as text, so the notices are only
    the second content block (#79 review 7: sdwire_cat's result would
    otherwise go out twice)."""

    @wraps(fn)
    def noted(*args, **kwargs):
        boards: list = []
        token = _CLAIM_BOARDS.set(boards)
        try:
            result = fn(*args, **kwargs)
        finally:
            _CLAIM_BOARDS.reset(token)
        if not isinstance(result, str):
            return result
        try:
            notices = _claim_notices(boards)
        except Exception:
            logger.debug("Claim notices failed", exc_info=True)
            notices = {}
        outdated = _outdated_notice()
        if outdated:
            notices["server_outdated"] = outdated
        if not notices:
            return result
        return CallToolResult(
            content=[
                TextContent(type="text", text=result),
                TextContent(type="text", text=json.dumps(notices, indent=2)),
            ],
            structured_content=(
                {"result": result, "claim_notices": notices} if structured else None
            ),
        )

    return noted


def _heartbeat_caller_session_claims() -> None:
    """A tool call is a sign of life: heartbeat the caller's session
    claims (#73). Over HTTP this is what keeps them; over stdio the server
    process does it too (_heartbeat_process_session)."""
    try:
        if _get_config().claims.enabled:
            _get_manager().heartbeat_session_claims(_caller_actor())
    except Exception:
        logger.debug("Session-claim heartbeat failed", exc_info=True)


_PARENT_GONE_WARNED = False


def _heartbeat_process_session() -> None:
    """Over stdio the session lasts as long as this process serves its
    client: heartbeat its session claims, from the sweep thread. Not once
    the client is gone (we were re-parented): the claims then expire
    after claims.session_timeout_minutes, unless the client's own calls
    still reach us and keep them."""
    global _PARENT_GONE_WARNED
    if _SESSION_KIND != "mcp-stdio" or not _get_config().claims.enabled:
        return
    if _PARENT_PID is not None and os.getppid() != _PARENT_PID:
        if not _PARENT_GONE_WARNED:
            _PARENT_GONE_WARNED = True
            logger.warning(
                "MCP client (pid %d) is gone; no longer keeping this "
                "session's claims alive",
                _PARENT_PID,
            )
        return
    from labctl.core.models import ClaimActor

    _get_manager().heartbeat_session_claims(ClaimActor(session_id=_SESSION_ID))


# mcp 2.x runs sync handlers (tools *and* resources) on worker threads; 1.x
# ran them inline on the event loop, which serialized them. Tools and some
# resources drive shared physical hardware — power plugs, SD muxes, serial
# consoles — so keep the 1.x one-at-a-time semantics for everything that
# touches hardware rather than let e.g. power_cycle and flash_image, or a
# power-state read and power_cycle, interleave on the same device.
# Not reentrant: a locked handler must not call another locked handler.
_HARDWARE_LOCK = threading.Lock()


def _serialized(func):
    """Run a handler under the process-wide hardware lock (see above).

    Use directly on resources that query hardware; tools get it via
    ``_with_mcp_activity``. DB-only resources and prompts stay unlocked.
    """

    @wraps(func)
    def wrapper(*args, **kwargs):
        with _HARDWARE_LOCK:
            return func(*args, **kwargs)

    return wrapper


# ---------------------------------------------------------------------------
# Two-step confirmation for destructive tools (D012)
# ---------------------------------------------------------------------------
#
# Annotations are hints a client may ignore, so the server enforces them:
# a tool annotated destructive, called without a token, does nothing and
# returns a plan plus a confirm_token. The token is random, single-use,
# expires after _CONFIRM_TTL_SECONDS, and is bound to the tool name and a
# digest of the exact (defaulted) arguments, so it can't be replayed or
# reused for a different call. Any attempt consumes it.

_CONFIRM_TTL_SECONDS = 120
_DESTRUCTIVE_TOOLS = frozenset(
    name for name, ann in TOOL_ANNOTATIONS.items() if ann.destructive_hint
)
# Tool -> function(arguments) -> dict shown as "will_do" in its
# confirmation (e.g. serial_send's exact bytes); ValueError refuses the call.
# The token is bound to the plan too: if it differs when the token is
# redeemed (e.g. the board's stored cycle delay changed), the call is
# refused and the caller asked for a new plan.
_CONFIRM_PREVIEWS: dict = {}


class _PreviewRefusal(Exception):
    """Raised by a preview to answer the call with ``response`` (e.g. a
    claim refusal) instead of a plan and token."""

    def __init__(self, response: str):
        super().__init__(response)
        self.response = response


# token -> (tool, call digest, expiry, user it was issued to (None = no
# auth), plan digest)
_pending_confirmations: dict[str, tuple[str, str, float, str | None, str]] = {}
_confirm_lock = threading.Lock()


def _confirmation_required(tool_name: str) -> bool:
    """Whether ``tool_name`` must be confirmed (config: mcp.confirm_*)."""
    if tool_name not in _DESTRUCTIVE_TOOLS:
        return False
    mcp_cfg = _get_config().mcp
    return mcp_cfg.confirm_destructive and tool_name not in mcp_cfg.confirm_exempt


def _call_digest(tool_name: str, arguments: dict) -> str:
    import hashlib

    canonical = json.dumps(
        {"tool": tool_name, "args": arguments}, sort_keys=True, default=str
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def _issue_confirmation(
    tool_name: str, arguments: dict, preview: dict | None = None
) -> str:
    import secrets

    token = secrets.token_urlsafe(16)
    now = _time_mod.monotonic()
    with _confirm_lock:
        # Drop expired tokens so the table can't grow without bound.
        for stale in [
            t for t, (_, _, exp, _, _) in _pending_confirmations.items() if exp < now
        ]:
            del _pending_confirmations[stale]
        _pending_confirmations[token] = (
            tool_name,
            _call_digest(tool_name, arguments),
            now + _CONFIRM_TTL_SECONDS,
            _authenticated_user(),
            _plan_digest(preview),
        )
    title = TOOL_ANNOTATIONS[tool_name].title
    response = {
        "status": "confirmation_required",
        "tool": tool_name,
        "action": title,
        "arguments": arguments,
    }
    if preview:
        response["will_do"] = preview
    return json.dumps(
        {
            **response,
            "confirm_token": token,
            "expires_in_seconds": _CONFIRM_TTL_SECONDS,
            "message": (
                f"'{title}' is destructive and has NOT been performed. Review "
                f"the arguments, then call {tool_name} again with exactly the "
                "same arguments plus confirm_token to proceed."
            ),
        },
        indent=2,
        default=str,
    )


def _plan_digest(preview) -> str:
    import hashlib

    return hashlib.sha256(
        json.dumps(preview, sort_keys=True, default=str).encode()
    ).hexdigest()


def _current_plan(tool_name: str, arguments: dict):
    """The tool's "will_do" plan for these arguments now (None without a
    preview); a call the preview refuses is a plan of its own."""
    preview = _CONFIRM_PREVIEWS.get(tool_name)
    if preview is None:
        return None
    try:
        return preview(arguments)
    except _PreviewRefusal as r:
        return {"refused": r.response}
    except ValueError as e:
        return {"refused": str(e)}


def _redeem_confirmation(
    tool_name: str, arguments: dict, token: str, plan=None
) -> str | None:
    """Consume ``token``; return None if valid for this call, else an error.

    ``plan`` is the call's "will_do" plan now; it must match the plan the
    token was issued with.

    Over authenticated HTTP a token is only good for the user it was issued
    to: tokens are random, but they appear in tool output and transcripts.
    """
    user = _authenticated_user()
    with _confirm_lock:
        entry = _pending_confirmations.get(token)
        # Another user's attempt must not burn the owner's token.
        if entry is not None and entry[3] == user:
            del _pending_confirmations[token]
    if entry is None:
        return "unknown or already-used confirm_token"
    issued_for, digest, expires, issued_to, plan_digest = entry
    if issued_to != user:
        return "confirm_token was issued to a different user"
    if _time_mod.monotonic() > expires:
        return "confirm_token expired"
    if issued_for != tool_name or digest != _call_digest(tool_name, arguments):
        return (
            "confirm_token was issued for a different call (tool or arguments differ)"
        )
    if plan_digest != _plan_digest(plan):
        return (
            "the plan changed since confirm_token was issued (now: "
            f"{json.dumps(plan, sort_keys=True, default=str)}), e.g. the "
            "board's stored cycle delay was changed"
        )
    return None


def _with_confirmation(func):
    """Add the confirm_token step to a destructive tool (see above).

    The wrapper exposes an extra optional ``confirm_token`` parameter in
    the tool's signature (so it appears in the MCP input schema) and adds a
    note to the description. Non-destructive tools are returned unchanged.
    """
    import inspect

    name = func.__name__
    if name not in _DESTRUCTIVE_TOOLS:
        return func
    sig = inspect.signature(func)

    @wraps(func)
    def wrapper(*args, confirm_token: str = "", **kwargs):
        if not _confirmation_required(name):
            return func(*args, **kwargs)
        bound = sig.bind(*args, **kwargs)
        bound.apply_defaults()
        arguments = dict(bound.arguments)
        if not confirm_token:
            preview = _CONFIRM_PREVIEWS.get(name)
            try:
                extra = preview(arguments) if preview else None
            except _PreviewRefusal as r:
                return r.response
            except ValueError as e:
                # Refuse a call that would fail anyway before handing out
                # a token for it.
                return f"Error: {e}"
            return _issue_confirmation(name, arguments, extra)
        problem = _redeem_confirmation(
            name, arguments, confirm_token, _plan_quietly(name, arguments)
        )
        if problem:
            return json.dumps(
                {
                    "status": "confirmation_failed",
                    "tool": name,
                    "error": problem,
                    "message": "Nothing was done. Call again without "
                    "confirm_token to get a new plan and token.",
                }
            )
        return func(*args, **kwargs)

    params = list(sig.parameters.values())
    params.append(
        inspect.Parameter(
            "confirm_token",
            inspect.Parameter.KEYWORD_ONLY,
            default="",
            annotation=str,
        )
    )
    wrapper.__signature__ = sig.replace(parameters=params)
    # The description is fixed at import, but confirmation can be turned off
    # or exempted per tool in config, so it must not promise a harmless
    # first call: say what the default is and how to tell what happened.
    wrapper.__doc__ = (func.__doc__ or "").rstrip() + (
        "\n\n    DESTRUCTIVE. By default this requires confirmation: a call "
        "without confirm_token returns status=confirmation_required with a "
        "plan and confirm_token and does nothing; call again with the same "
        "arguments plus confirm_token to act. The server can be configured "
        "to skip confirmation (mcp.confirm_destructive / mcp.confirm_exempt): "
        "if a response is not status=confirmation_required, the action WAS "
        "performed. Never call this just to preview.\n"
    )
    return wrapper


def _with_mcp_activity(func):
    """Serialize one tool call and scope audit attribution to the MCP session.

    Destructive tools also get the two-step confirmation (_with_confirmation)
    inside the attribution but *outside* the lock: a plan is issued, and a
    confirm_token checked and consumed, when the call arrives, before
    waiting for the hardware lock. Otherwise a confirming call queued
    behind a long boot_test/flash could be refused as expired although it
    arrived in time. Issuing a plan touches no hardware, so it needs no
    lock, but a claim refusal while planning is still the caller's.
    """

    @wraps(func)
    def locked(*args, **kwargs):
        with _hardware():
            return func(*args, **kwargs)

    return _attributed(func, _with_confirmation(locked))


class _LockUnless:
    """Holds ``lock``, unless ``give_up()`` returns a reason while it is
    waited for: raises HardwareWaitEnded then."""

    def __init__(self, lock, give_up):
        self._lock = lock
        self._give_up = give_up

    def __enter__(self):
        from labctl.serial.boot_test import HardwareWaitEnded

        while not self._lock.acquire(timeout=_LOCK_WAIT_CHECK_SECONDS):
            reason = self._give_up()
            if reason:
                raise HardwareWaitEnded(str(reason))

    def __exit__(self, *exc) -> None:
        self._lock.release()


_LOCK_WAIT_CHECK_SECONDS = 1.0


@contextmanager
def _hardware(give_up=None):
    """Hold _HARDWARE_LOCK, as this call. ``give_up``: see _LockUnless."""
    lock = _LockUnless(_HARDWARE_LOCK, give_up) if give_up else _HARDWARE_LOCK
    with _noting_the_wait(lock):
        token = _HOLDS_HARDWARE_LOCK.set(True)
        try:
            yield
        finally:
            _HOLDS_HARDWARE_LOCK.reset(token)


def _with_mcp_self_locked_activity(func):
    """_with_mcp_activity for boot_test, which takes the hardware lock
    itself, for its checks, its deploy and each power cycle, and leaves it
    to other boards' calls while a board boots (D030)."""
    return _attributed(func, _with_confirmation(func))


@contextmanager
def _noting_the_wait(lock):
    """Hold ``lock``; the call's progress says so while it waits for it."""
    note = _PROGRESS_NOTE.get()
    if note is not None:
        note.waiting = True
    with lock:
        if note is not None:
            note.waiting = False
        yield


# True while this call holds _HARDWARE_LOCK (set by _with_mcp_activity).
_HOLDS_HARDWARE_LOCK: ContextVar[bool] = ContextVar(
    "labctl_mcp_holds_hardware_lock", default=False
)


def _sleep_unlocked(seconds: float) -> None:
    """Sleep with _HARDWARE_LOCK released when this call holds it, so a
    power_on waiting out its outlet's cycle delay (#141, D027) doesn't
    stall every other board's tools. The wait re-reads the outlet's
    record after it, so a switch sent meanwhile is seen."""
    if not _HOLDS_HARDWARE_LOCK.get():
        _time_mod.sleep(seconds)
        return
    _HARDWARE_LOCK.release()
    try:
        _time_mod.sleep(seconds)
    finally:
        _HARDWARE_LOCK.acquire()


# Read-only tools whose hardware access has its own, narrower lock, so
# they needn't queue behind every other MCP hardware call (D017). The
# capture and boot test tools here only ask about, or end, something this
# process is doing (D029, D030). The tools that return a database-only
# resource's data don't take the lock either, as the resource doesn't
# (D039): a board's address mustn't wait for another board's flash_image.
_UNLOCKED_READ_TOOLS = frozenset(
    {
        "sbc_list",
        "sbc_info",
        "serial_device_list",
        "sdwire_list",
        "claim_history",
        "claim_metrics",
        "activity_list",
        "power_read",
        "power_samples",
        "power_watch",
        "boot_test_status",
        "boot_test_stop",
        "serial_capture_status",
        "serial_capture_stop",
    }
)


def _with_mcp_read_activity(func):
    """_with_mcp_activity without the hardware lock, for the tools in
    _UNLOCKED_READ_TOOLS (D017): they change no hardware (power_watch
    writes a database row only) and are not destructive.

    The lock serializes calls that change hardware. A meter read changes
    nothing, and its plug's own lock (the per-strip Kasa lock, per
    process) keeps it from overlapping this server's switching on the
    same strip; under _HARDWARE_LOCK it would wait out another board's
    minutes-long boot_test, which skews the ``server_time`` an agent
    brackets a workload with. The database opens a connection per call
    (WAL), as the CLI, web and daemon processes already share it.
    Attribution and the claim heartbeat are as for every tool.
    """
    name = func.__name__
    annotations = TOOL_ANNOTATIONS[name]
    if name not in _UNLOCKED_READ_TOOLS or annotations.destructive_hint:
        raise ValueError(f"{name} must run under the hardware lock")
    wrapper = _attributed(func, func)
    wrapper.labctl_unlocked_read = True  # tests pin which tools skip the lock
    return wrapper


def _attributed(func, call):
    """``call`` (``func``, wrapped), scoped to the caller's MCP session for
    audit attribution, with the session claims' heartbeat."""

    @wraps(call)
    def attributed(*args, **kwargs):
        # The session ID names the user over authenticated HTTP; the agent
        # is the name the caller gave (claim_sbc agent_name), if any.
        token = _CURRENT_TOOL.set(func.__name__)
        try:
            with audit.activity_context(
                _get_session_id(), "mcp", agent=_given_agent_name()
            ):
                _heartbeat_caller_session_claims()
                return call(*args, **kwargs)
        finally:
            _CURRENT_TOOL.reset(token)

    return attributed


# The tool being called, for claim_refused events (#60).
_CURRENT_TOOL: ContextVar[Optional[str]] = ContextVar("labctl_mcp_tool", default=None)


# False while the confirming call recomputes its plan to compare it: that
# recheck answers "confirmation_failed", not a claim refusal (the call
# itself, or a retry, refuses and records it).
_RECORD_REFUSALS: ContextVar[bool] = ContextVar("labctl_mcp_record", default=True)


def _record_refusal(
    manager, sbc_name: str, reason: str, claim=None, released_claim=None
) -> None:
    """Record a claim refusal of this tool call (#60)."""
    if not _RECORD_REFUSALS.get():
        return
    manager.record_claim_refusal(
        sbc_name,
        reason,
        claim=claim,
        attempted=_CURRENT_TOOL.get(),
        released_claim=released_claim,
    )


def _plan_quietly(name: str, arguments: dict):
    """_current_plan without recording a claim refusal (see above)."""
    token = _RECORD_REFUSALS.set(False)
    try:
        return _current_plan(name, arguments)
    finally:
        _RECORD_REFUSALS.reset(token)


# A part of a text file can start or end inside a UTF-8 character, which
# fails as binary_content.
_SDWIRE_TEXT_PARTS_HINT = (
    "; read a text file in parts with encoding='base64', since a part can "
    "start or end inside a UTF-8 character"
)


def _sdwire_parts_hint(suggestion: str, encoding: str) -> str:
    """``suggestion`` (advice to read in parts), plus the base64 advice
    when the caller is reading text."""
    return suggestion + (_SDWIRE_TEXT_PARTS_HINT if encoding == "text" else "")


# Room for sdwire_cat's metadata (names, path, claim advisory) on top of
# mcp.max_read_mb of content.
_SDWIRE_RESULT_SLACK = 64 * 1024


_SDWIRE_DEFAULT_MAX_BYTES = 1024 * 1024


def _sdwire_max_read_bytes(encoding: str, result_limit: int) -> int:
    """The most file bytes one sdwire_cat call may read with ``encoding``
    so that the content stays within ``result_limit`` (mcp.max_read_mb):
    hex doubles, base64 adds a third. Text gets the same 3/4 as base64,
    leaving some room for JSON escapes. The result is measured as sent,
    escaped twice (once in the result's JSON, again in the JSON-RPC
    message), so a newline or tab costs 3 bytes and a quote 4: text heavy
    in those can be refused as result_too_large below max_bytes."""
    if encoding == "hex":
        return result_limit // 2
    return result_limit // 4 * 3


def _binary_content_message(path: str, offset: int, length: int | None) -> str:
    """binary_content's message: a range can cut a UTF-8 character, which
    fails as invalid UTF-8 although the file is text."""
    if offset == 0 and length is None:
        return f"File is not valid UTF-8: {path}"
    return (
        f"Range is not valid UTF-8: {path} (the file may be text: a range "
        "that starts or ends inside a UTF-8 character fails this way; read "
        "it in parts with encoding='base64')"
    )


def _sdwire_size_error(
    message: str,
    encoding: str,
    result_limit: int,
    length: int | None,
    max_bytes: int,
    requested_max_bytes: int | None = None,
) -> str:
    """sdwire_cat's size_limit_exceeded: what to do next depends on
    whether the caller already asked for a range, and on whether
    max_bytes can still go up. ``requested_max_bytes`` is the caller's
    max_bytes when it was lowered to the limit, so the message doesn't
    quote a value the caller never sent."""
    cap = _sdwire_max_read_bytes(encoding, result_limit)
    if requested_max_bytes is None and length is not None and length > cap:
        # max_bytes was never sent: don't quote it (#79 review 8).
        message = (
            f"length {length} is over this server's per-call limit ({cap} "
            f"bytes with encoding='{encoding}')"
        )
    elif requested_max_bytes is not None and requested_max_bytes != max_bytes:
        message += (
            f" (max_bytes {requested_max_bytes} was lowered to this server's "
            f"limit, {max_bytes} with encoding='{encoding}')"
        )
    if length is not None and length <= cap:
        suggestion = (
            f"Pass max_bytes={length} with this length (max_bytes can be up "
            f"to {cap} with encoding='{encoding}')"
        )
    elif length is not None:
        suggestion = (
            f"Read at most {cap} bytes per call with encoding='{encoding}' "
            "(smaller length, more calls), or compare the file with sdwire_hash"
        )
    elif max_bytes < cap:
        suggestion = (
            f"Raise max_bytes (up to {cap} with encoding='{encoding}'), read "
            "the file in parts with offset and length, or compare it with "
            "sdwire_hash"
        )
    else:
        suggestion = (
            f"max_bytes is already this server's limit ({cap} with "
            f"encoding='{encoding}'): read the file in parts with offset and "
            f"length (at most {cap} per call), or compare it with sdwire_hash"
        )
    return _sdwire_read_error(
        "size_limit_exceeded",
        message,
        max_read_bytes=cap,
        suggestion=_sdwire_parts_hint(suggestion, encoding),
    )


def _sdwire_read_error(error: str, message: str, **extra) -> str:
    payload = {"error": error, "message": message}
    payload.update(extra)
    return json.dumps(payload)


def _structured_claim_advisory(manager, sbc_name: str) -> list[dict]:
    """Return pending release requests in structured form for JSON tools."""
    from labctl.core.models import UnknownSBCError

    try:
        claim = manager.get_active_claim(sbc_name)
    except UnknownSBCError:
        return []
    if claim is None or not _caller_actor().holds(claim):
        return []
    return [
        {"requested_by": req.requested_by, "reason": req.reason}
        for req in claim.pending_requests
    ]


def _sdwire_host_switch_guard_mcp(
    sbc_name: str, sbc, force: bool = False, allow_force_override: bool = False
) -> str | None:
    """Refuse host-mode switching unless the SBC's plug reports it OFF
    (power_guard.check_board_off: no plug, a plug that can't be read, or
    another state refuse too), unless ``force``."""
    if force:
        return None
    from labctl.sdwire.power_guard import (
        POWERED_ON,
        board_off_problem_text,
        check_board_off,
    )

    check = check_board_off(sbc)
    if check.is_off:
        return None
    advice = (
        "Power off before switching SD to host mode."
        if check.problem == POWERED_ON
        else "Make sure the board is off first."
    )
    override = (
        " Use force=true to override (risks SD card corruption)."
        if allow_force_override
        else ""
    )
    return f"Error: {board_off_problem_text(sbc_name, check)}. {advice}{override}"


def _sdwire_read_power_refusal(sbc_name: str, sbc, check=None) -> str | None:
    """Strict power check for the read-only SD tools: proceed only on OFF
    (power_guard.check_board_off, as ``sdwire_to_host``), because pulling
    the card from a running board can corrupt it. ``check`` is a
    BoardOffCheck already made. Returns a ``_sdwire_read_error`` payload
    or None.
    """
    from labctl.sdwire.power_guard import (
        POWERED_ON,
        board_off_problem_text,
        check_board_off,
    )

    if check is None:
        check = check_board_off(sbc)
    if check.is_off:
        return None
    text = board_off_problem_text(sbc_name, check, sentence_start=True)
    if check.problem == POWERED_ON:
        return _sdwire_read_error(
            "powered_on", f"{text}. Power off before switching SD to host mode."
        )
    return _sdwire_read_error(
        "power_unknown",
        f"{text}. Once you've made sure the board is off, call "
        "sdwire_to_host(force=true), then retry: a card already on the host "
        "is read in place.",
    )


def _sdwire_read_access(sbc_name: str, sbc, ctrl) -> tuple[bool, str | None]:
    """How a read-only SD tool reaches the card (power_guard.read_access,
    shared with the CLI): ``(needs_switch, refusal)``. Callers hold the
    hardware lock, so detection and switching aren't raced by other calls
    in this MCP server. Other processes (the CLI, another MCP server) are
    not covered; claims are the cross-process guard.
    """
    from labctl.sdwire.power_guard import read_access

    needs_switch, check = read_access(sbc, ctrl)
    if check is not None:
        return False, _sdwire_read_power_refusal(sbc_name, sbc, check)
    return needs_switch, None


# ---------------------------------------------------------------------------
# Resources (read-only data)
# ---------------------------------------------------------------------------


@mcp.resource("lab://sbcs")
def list_sbcs() -> str:
    """List all SBCs in the lab with their status, project, IP, and power plug info."""
    manager = _get_manager()
    sbcs = manager.list_sbcs()
    return json.dumps([_sbc_to_dict(s) for s in sbcs], indent=2)


@mcp.resource("lab://sbcs/{sbc_name}")
def get_sbc_details(sbc_name: str) -> str:
    """Get full details for a specific SBC including serial ports, network, and power."""  # noqa: E501
    manager = _get_manager()
    sbc = manager.get_sbc_by_name(sbc_name)
    if not sbc:
        return json.dumps({"error": f"SBC '{sbc_name}' not found"})
    return json.dumps(_sbc_to_dict(sbc), indent=2)


@mcp.resource("lab://power/{sbc_name}")
@_serialized
def get_power_state(sbc_name: str) -> str:
    """Get current power state for an SBC (on/off/unknown)."""
    from labctl.power import PowerController

    manager = _get_manager()
    sbc = manager.get_sbc_by_name(sbc_name)
    if not sbc:
        return json.dumps({"error": f"SBC '{sbc_name}' not found"})
    if not sbc.power_plug:
        return json.dumps({"error": f"No power plug assigned to '{sbc_name}'"})

    try:
        controller = PowerController.from_plug(sbc.power_plug)
        state = controller.get_state()
        return json.dumps(
            {
                "sbc": sbc_name,
                "state": state.value,
                "plug_type": sbc.power_plug.plug_type.value,
                "address": sbc.power_plug.address,
            }
        )
    except RuntimeError as e:
        return json.dumps({"sbc": sbc_name, "state": "error", "error": str(e)})


@mcp.resource("lab://serial-devices")
def list_serial_devices() -> str:
    """List all registered USB-serial adapters."""
    manager = _get_manager()
    devices = manager.list_serial_devices()
    return json.dumps(
        [
            {
                "name": d.name,
                "usb_path": d.usb_path,
                "vendor": d.vendor,
                "model": d.model,
                "serial_number": d.serial_number,
            }
            for d in devices
        ],
        indent=2,
    )


@mcp.resource("lab://ports")
def list_ports() -> str:
    """List all serial port assignments with aliases and SBC mappings."""
    manager = _get_manager()
    ports = manager.list_serial_ports()
    sbc_names = {s.id: s.name for s in manager.list_sbcs()}
    return json.dumps(
        [
            {
                "sbc": sbc_names.get(p.sbc_id, f"#{p.sbc_id}"),
                "type": p.port_type.value,
                "alias": p.alias,
                "device": p.device_path,
                "tcp_port": p.tcp_port,
                "baud_rate": p.baud_rate,
                "serial_device": p.serial_device.name if p.serial_device else None,
            }
            for p in ports
        ],
        indent=2,
    )


@mcp.resource("lab://health/{sbc_name}")
@_serialized
def get_health(sbc_name: str) -> str:
    """Run a live health check on an SBC and return results."""
    from labctl.core.config import load_config
    from labctl.health.checks import HealthChecker

    manager = _get_manager()
    config = load_config()
    sbc = manager.get_sbc_by_name(sbc_name)
    if not sbc:
        return json.dumps({"error": f"SBC '{sbc_name}' not found"})

    checker = HealthChecker(
        ping_timeout=config.health.ping_timeout,
        serial_timeout=config.health.serial_timeout,
    )
    summary = checker.check_sbc(sbc)

    return json.dumps(
        {
            "sbc": sbc_name,
            "ping": (
                {
                    "success": summary.ping_result.success,
                    "message": summary.ping_result.message,
                }
                if summary.ping_result
                else None
            ),
            "serial": (
                {
                    "success": summary.serial_result.success,
                    "message": summary.serial_result.message,
                }
                if summary.serial_result
                else None
            ),
            "power": {
                "state": summary.power_state.value if summary.power_state else None,
                "success": (
                    summary.power_result.success if summary.power_result else None
                ),
                "message": (
                    summary.power_result.message if summary.power_result else None
                ),
            },
            "recommended_status": (
                summary.recommended_status.value if summary.recommended_status else None
            ),
        },
        indent=2,
    )


@mcp.resource("lab://status")
@_serialized
def get_status_overview() -> str:
    """Get a dashboard-style overview of all SBCs with power states."""
    from labctl.power import PowerController

    manager = _get_manager()
    sbcs = manager.list_sbcs()
    result = []

    for sbc in sbcs:
        entry = {
            "name": sbc.name,
            "project": sbc.project or "-",
            "status": sbc.status.value,
            "ip": sbc.primary_ip or "-",
            "power": "-",
        }

        if sbc.power_plug:
            try:
                controller = PowerController.from_plug(sbc.power_plug)
                state = controller.get_state()
                entry["power"] = state.value
            except Exception:
                entry["power"] = "error"

        result.append(entry)

    return json.dumps(result, indent=2)


# ---------------------------------------------------------------------------
# Tools (actions)
# ---------------------------------------------------------------------------


# The tools below give clients without resource support the data of the
# resources no other tool returns (#103, D039). They return what the
# resource returns, and sbc_info more. The two that query plugs hold the
# hardware lock already (_with_mcp_activity), and it isn't reentrant, so
# they call the resource function without its own locking (__wrapped__).


@mcp.tool(annotations=TOOL_ANNOTATIONS["sbc_list"])
@_with_mcp_read_activity
def sbc_list() -> str:
    """List every SBC with its registered details (read-only).

    Returns a JSON array: name, project, description, ssh_user, status,
    primary_ip, and the serial ports, network addresses, power plug and
    SDWire that are registered for each. IP addresses are as registered,
    not probed. sbc_info gives one board's port_name values, address
    dates, relay bindings and claim as well; lab_status gives live power
    states.
    """
    return list_sbcs()


@mcp.tool(annotations=TOOL_ANNOTATIONS["sbc_info"])
@_with_mcp_read_activity
def sbc_info(sbc_name: str) -> str:
    """Get an SBC's details: addresses, serial ports, power outlet, SDWire,
    relay bindings and claim (read-only; no board or plug is contacted).

    Returns JSON:
    - primary_ip, and network_addresses: each with type (ethernet, wifi),
      ip, mac, hostname, source (always "registered"), registered_at (when
      an address of this type was first registered) and last_set_at (when
      it was last set; null when labctl no longer has a record, which it
      keeps for 30 days).
      Addresses are as registered with set_network_address, NOT probed:
      labctl doesn't discover them or follow DHCP, so one may be stale,
      and the hostname may resolve to another interface's address.
      run_health_check pings primary_ip.
    - serial_ports: port_name is the name serial_capture and serial_send
      take (null: the port needs an alias first).
    - power_plug (type, address, index: the outlet) and sdwire, null when
      the board has none; bindings: its relays.
    - claimed, and claim: who holds the board now, or null.
    - name, project, description, ssh_user, custody_ack_required, and
      status as last recorded, not checked now.

    Args:
        sbc_name: Name of the SBC (sbc_list lists them)
    """
    _note_claim_board(sbc_name)
    manager = _get_manager()
    sbc = manager.get_sbc_by_name(sbc_name)
    if not sbc:
        return _unknown_sbc(sbc_name)
    return json.dumps(_sbc_details(manager, sbc), indent=2)


def _unknown_sbc(sbc_name: str) -> str:
    return json.dumps(
        {"error": "unknown_sbc", "message": f"SBC '{sbc_name}' not found"}
    )


@mcp.tool(annotations=TOOL_ANNOTATIONS["power_state"])
@_with_mcp_activity
def power_state(sbc_name: str) -> str:
    """Read whether an SBC's plug outlet is on or off now (read-only).

    Works with every plug type; power_read gives watts, where the plug
    meters. Returns JSON: sbc, state (on, off, unknown, or error with an
    "error" message), plug_type, address.

    Args:
        sbc_name: Name of the SBC
    """
    # Read-only: never refused, but it keeps your own claim alive and
    # carries its claim notices, as power_read does.
    _check_claim(_get_manager(), sbc_name, mutating=False)
    return get_power_state.__wrapped__(sbc_name)


@mcp.tool(annotations=TOOL_ANNOTATIONS["lab_status"])
@_with_mcp_activity
def lab_status() -> str:
    """Overview of every SBC with its live power state (read-only).

    Returns a JSON array: name, project, status (as last recorded), ip (as
    registered) and power (on, off, unknown, error, or "-" without a plug).
    It asks each plug in turn; for the registered details alone use
    sbc_list, which contacts nothing.
    """
    return get_status_overview.__wrapped__()


@mcp.tool(annotations=TOOL_ANNOTATIONS["serial_device_list"])
@_with_mcp_read_activity
def serial_device_list() -> str:
    """List registered USB-serial adapters, assigned to a board or not
    (read-only). serial_discover scans for the connected ones."""
    return list_serial_devices()


@mcp.tool(annotations=TOOL_ANNOTATIONS["power_on"])
@_with_mcp_activity
def power_on(sbc_name: str, no_wait: StrictBool = False, reason: str = "") -> str:
    """Turn on power to an SBC.

    Relays bound to the SBC with sample_phase=pre_power (e.g. a recovery
    strap) are set to their desired state first; if one can't be set,
    power is not switched.

    If labctl switched the outlet off less than its cycle delay ago (the
    delay power_cycle waits between off and on), this waits for the rest
    before switching on, and the result says how long. That rest protects
    the board's hardware: skip it (no_wait) only when you have a reason,
    and give it; it goes in the activity stream with how much of the
    delay was left.

    Args:
        sbc_name: Name of the SBC to power on
        no_wait: Skip the rest of the cycle delay. Requires reason.
        reason: Why the wait is skipped (required with no_wait, refused
            without it)
    """
    from labctl.power import PowerController

    if no_wait and not reason.strip():
        return (
            "Error: no_wait needs a reason: say why the board can't wait out "
            "its cycle delay. Nothing was switched."
        )
    if reason.strip() and not no_wait:
        return "Error: reason goes with no_wait. Nothing was switched."
    manager = _get_manager()
    claim_err = _check_claim(manager, sbc_name, mutating=True)
    if claim_err:
        return claim_err
    sbc = manager.get_sbc_by_name(sbc_name)
    if not sbc:
        return f"Error: SBC '{sbc_name}' not found"
    if not sbc.power_plug:
        return f"Error: No power plug assigned to '{sbc_name}'"

    from labctl.actuators.runtime import (
        ActuationError,
        ClaimLostDuringWait,
        OutletWait,
        power_on_with_bindings,
    )

    def claim_still_held():
        # The claim may have lapsed or been taken while it waited (#143);
        # the lock was released meanwhile (_sleep_unlocked).
        err = _check_claim(manager, sbc_name, mutating=True)
        if err:
            raise ClaimLostDuringWait(sbc_name, err)

    wait = OutletWait()
    try:
        controller = PowerController.from_plug(sbc.power_plug)
        # Renews the caller's claim through a long wait.
        with _claim_keepalive(manager, sbc_name):
            switched = power_on_with_bindings(
                manager,
                sbc,
                controller,
                no_wait=no_wait,
                reason=reason.strip() or None,
                wait=wait,
                sleep_fn=_sleep_unlocked,
                after_wait=claim_still_held,
            )
        if switched:
            note = wait.note()
            result = f"Power ON: {sbc_name}" + (f" ({note})" if note else "")
            advisory = _claim_advisory(manager, sbc_name)
            return f"{result}\n\n{advisory}" if advisory else result
        return f"Failed to power on {sbc_name}"
    except ClaimLostDuringWait as e:
        return e.refusal
    except (RuntimeError, ActuationError) as e:
        return f"Error: {e}"


@mcp.tool(annotations=TOOL_ANNOTATIONS["power_off"])
@_with_mcp_activity
def power_off(sbc_name: str) -> str:
    """Turn off power to an SBC.

    Args:
        sbc_name: Name of the SBC to power off
    """
    from labctl.power import PowerController

    manager = _get_manager()
    claim_err = _check_claim(manager, sbc_name, mutating=True)
    if claim_err:
        return claim_err
    sbc = manager.get_sbc_by_name(sbc_name)
    if not sbc:
        return f"Error: SBC '{sbc_name}' not found"
    if not sbc.power_plug:
        return f"Error: No power plug assigned to '{sbc_name}'"

    try:
        from labctl.actuators.runtime import power_off_board

        controller = PowerController.from_plug(sbc.power_plug)
        if power_off_board(manager, sbc, controller):
            result = f"Power OFF: {sbc_name}"
            advisory = _claim_advisory(manager, sbc_name)
            return f"{result}\n\n{advisory}" if advisory else result
        return f"Failed to power off {sbc_name}"
    except RuntimeError as e:
        return f"Error: {e}"


@mcp.tool(annotations=TOOL_ANNOTATIONS["power_cycle"])
@_with_mcp_activity
def power_cycle(sbc_name: str, delay: Optional[float] = None) -> str:
    """Power cycle an SBC (turn off, wait, turn on).

    Relays bound with sample_phase=pre_power are set to their desired
    state before power comes back on. They are checked before power-off,
    so a relay that can't be opened leaves the board running.

    The plug outlet is switched, so boards sharing the SBC's outlet are
    cycled too: their pre_power relays are checked and set the same way,
    and a claim someone else holds on one of them refuses the call.

    Args:
        sbc_name: Name of the SBC to power cycle
        delay: Seconds to wait between off and on, 0 to 86400. Omitted:
            the largest stored cycle delay among the boards sharing the
            plug outlet (each counts as 3.0 if it has none). That is also
            the minimum: a smaller value is raised to it, and the result
            names the board it came from (a negative one is an error).
    """
    from labctl.power import PowerController

    manager = _get_manager()
    claim_err = _check_claim(manager, sbc_name, mutating=True)
    if claim_err:
        return claim_err
    sbc = manager.get_sbc_by_name(sbc_name)
    if not sbc:
        return f"Error: SBC '{sbc_name}' not found"
    if not sbc.power_plug:
        return f"Error: No power plug assigned to '{sbc_name}'"

    from labctl.actuators.runtime import (
        ActuationError,
        board_cycle_delay,
        power_cycle_with_bindings,
    )

    try:
        effective = board_cycle_delay(manager, sbc, delay)
    except ValueError as e:  # nothing switched
        return f"Error: {e}"
    try:
        controller = PowerController.from_plug(sbc.power_plug)
        if power_cycle_with_bindings(manager, sbc, controller, effective):
            result = f"Power cycled: {sbc_name} (delay: {effective.seconds}s)"
            note = effective.raised_note()
            if note:
                result += f"; {note}, so it was raised"
            elif effective.from_other_board(sbc_name):
                # A board sharing the outlet sets the wait: say which.
                result += f"; the {effective.source}"
            advisory = _claim_advisory(manager, sbc_name)
            return f"{result}\n\n{advisory}" if advisory else result
        return f"Failed to power cycle {sbc_name}"
    except (RuntimeError, ActuationError, ValueError) as e:
        return f"Error: {e}"


@mcp.tool(annotations=TOOL_ANNOTATIONS["power_read"])
@_with_mcp_read_activity
def power_read(sbc_name: str) -> str:
    """Read the power an SBC draws now, at its plug outlet (read-only).

    Returns JSON: watts, volts, amps, outlet_on, measured_at (when labctl's
    read completed), server_time (labctl's clock now) and the plug
    (type, address, index). outlet_shared_with lists other boards on the
    same outlet: the reading includes them.

    The reading is at the wall: it includes the board's power supply and
    its loss, so it runs higher than on-board rail sensors. To bracket a
    workload, use labctl's clock: note server_time from a call just
    before and just after it, rather than your own clock.

    Errors (JSON "error"): sbc_not_found, no_power_plug, not_metering
    (the plug can't report power), missing_extra (the plug's library isn't
    installed on the server), read_failed, internal_error.

    Args:
        sbc_name: Name of the SBC
    """
    from labctl.power.metering import error_code, read_sbc_power

    manager = _get_manager()
    # Read-only: never refused, but it keeps your own claim alive and
    # carries its claim notices.
    _check_claim(manager, sbc_name, mutating=False)
    sbc = manager.get_sbc_by_name(sbc_name)

    def error(code: str, message: str) -> str:
        return json.dumps({"error": code, "sbc_name": sbc_name, "message": message})

    if not sbc:
        return error("sbc_not_found", f"SBC '{sbc_name}' not found")
    try:
        return json.dumps(read_sbc_power(manager, sbc), indent=2)
    except Exception as e:  # every failure is a structured error
        return error(error_code(e)[0], str(e))


@mcp.tool(annotations=TOOL_ANNOTATIONS["power_samples"])
@_with_mcp_read_activity
def power_samples(
    sbc_name: str,
    since: str,
    until: str = "",
    include_samples: StrictBool = False,
    max_samples: int = 200,
) -> str:
    """An SBC's power over a time window, from labctl's stored readings
    (read-only): energy and how much of the window the readings cover.

    The monitor daemon reads every metered outlet about every 5 s, and a
    watched one (power_watch) about 3 times a second. To measure a
    workload: power_watch the board, note server_time from a labctl call
    just before the workload and just after it, then ask for that window.
    Asked right after until, the window's end may not be covered yet (the
    next reading is still to come): readings_pending and a note say how
    long to wait.
    Times are labctl's clock (ISO-8601; without an offset, UTC).

    Returns JSON: energy_joules and mean_watts (over the covered time),
    min_watts, max_watts, sample_count, coverage (0-1: the share of the
    window with readings no more than 3 baseline intervals apart; below 1
    means gaps, listed in gaps, longest first), server_time, the plug,
    outlet_shared_with (other boards on the outlet: the readings include
    them) and poller (running, and this board's sampling state). A warning
    says when no poller is running. until defaults to now; a later one is
    clipped to now (until_clipped). include_samples adds the readings as
    {at, watts} points, averaged into max_samples buckets when there are
    more.

    Errors (JSON "error"): sbc_not_found, no_power_plug, invalid_window
    (unreadable times, until not after since, or over 7 days), no_poller
    (no power poller running and no readings in the window), not_metering,
    internal_error.

    Args:
        sbc_name: Name of the SBC
        since: Window start (ISO-8601, e.g. a server_time)
        until: Window end (default: now)
        include_samples: Also return the readings
        max_samples: The most points returned (1-2000)
    """
    from labctl.power.metering import error_code
    from labctl.power.samples import sbc_window

    manager = _get_manager()
    # Read-only: never refused, but it keeps your own claim alive.
    _check_claim(manager, sbc_name, mutating=False)
    sbc = manager.get_sbc_by_name(sbc_name)

    def error(code: str, message: str) -> str:
        return json.dumps({"error": code, "sbc_name": sbc_name, "message": message})

    if not sbc:
        return error("sbc_not_found", f"SBC '{sbc_name}' not found")
    try:
        result = sbc_window(
            manager,
            sbc,
            since,
            until,
            sample_interval_seconds=(
                _get_config().power_sampling.sample_interval_seconds
            ),
            include_samples=include_samples,
            max_samples=max_samples,
        )
        return json.dumps(result, indent=2)
    except Exception as e:  # every failure is a structured error
        return error(error_code(e)[0], str(e))


@mcp.tool(annotations=TOOL_ANNOTATIONS["power_watch"])
@_with_mcp_read_activity
def power_watch(sbc_name: str, minutes: float = 10) -> str:
    """Sample an SBC's power faster for a while, for power_samples over a
    workload: its outlet is read about 3 times a second instead of about
    every 5 s. Call it before the workload starts. minutes=0 stops the
    board's watches now. Watched outlets on one strip share its query
    budget. Recorded in the activity stream; not claim-gated (it changes
    nothing on the board). It doesn't wait for other tools' hardware calls.

    Returns JSON: watching, until (when the watch ends: a longer watch
    already running is kept), watch_hz, server_time, poller (running). A
    warning says when no power poller is running.

    Errors (JSON "error"): sbc_not_found, no_power_plug, invalid_window
    (minutes not a number of 0 or more), internal_error.

    Args:
        sbc_name: Name of the SBC
        minutes: How long to watch (at most power_sampling.max_watch_minutes,
            120 by default); 0 stops
    """
    from labctl.power.metering import error_code
    from labctl.power.samples import sbc_watch

    manager = _get_manager()
    _check_claim(manager, sbc_name, mutating=False)
    sbc = manager.get_sbc_by_name(sbc_name)

    def error(code: str, message: str) -> str:
        return json.dumps({"error": code, "sbc_name": sbc_name, "message": message})

    if not sbc:
        return error("sbc_not_found", f"SBC '{sbc_name}' not found")
    sampling = _get_config().power_sampling
    try:
        result = sbc_watch(
            manager,
            sbc,
            minutes,
            max_minutes=sampling.max_watch_minutes,
            watch_hz=sampling.watch_hz,
        )
        return json.dumps(result, indent=2)
    except Exception as e:  # every failure is a structured error
        return error(error_code(e)[0], str(e))


@mcp.tool(annotations=TOOL_ANNOTATIONS["run_health_check"])
@_with_mcp_activity
def run_health_check(sbc_name: str = "") -> str:
    """Run health checks on one or all SBCs and return results.

    Args:
        sbc_name: Name of a specific SBC to check, or omit for all SBCs
    """
    from labctl.core.config import load_config
    from labctl.health.checks import HealthChecker

    manager = _get_manager()
    config = load_config()

    checker = HealthChecker(
        ping_timeout=config.health.ping_timeout,
        serial_timeout=config.health.serial_timeout,
    )

    if sbc_name:
        sbc = manager.get_sbc_by_name(sbc_name)
        if not sbc:
            return f"Error: SBC '{sbc_name}' not found"
        sbcs = [sbc]
    else:
        sbcs = manager.list_sbcs()

    results = checker.check_all(sbcs)

    output = []
    for name, summary in results.items():
        entry = {"sbc": name}
        if summary.ping_result:
            entry["ping"] = summary.ping_result.success
        if summary.serial_result:
            entry["serial"] = summary.serial_result.success
        if summary.power_state:
            entry["power"] = summary.power_state.value
        if summary.recommended_status:
            entry["status"] = summary.recommended_status.value
        # The rest of what lab://health gives: whether the plug could be
        # read, and why each check passed or failed.
        if summary.power_result:
            entry["power_success"] = summary.power_result.success
        entry["messages"] = {
            check: result.message
            for check, result in (
                ("ping", summary.ping_result),
                ("serial", summary.serial_result),
                ("power", summary.power_result),
            )
            if result
        }
        output.append(entry)

    return json.dumps(output, indent=2)


@mcp.tool(annotations=TOOL_ANNOTATIONS["add_sbc"])
@_with_mcp_activity
def add_sbc(
    name: str,
    project: str = "",
    description: str = "",
    ssh_user: str = "root",
) -> str:
    """Create a new SBC record in the lab inventory.

    Args:
        name: Unique name for the SBC (e.g., 'rpi4-01', 'jetson-nano-2')
        project: Project this SBC belongs to
        description: Human-readable description
        ssh_user: SSH username for remote access (default: root)
    """
    manager = _get_manager()

    try:
        sbc = manager.create_sbc(
            name=name,
            project=project or None,
            description=description or None,
            ssh_user=ssh_user,
        )
        return json.dumps({"created": _sbc_to_dict(sbc)}, indent=2)
    except Exception as e:
        return f"Error: {e}"


@mcp.tool(annotations=TOOL_ANNOTATIONS["remove_sbc"])
@_with_mcp_activity
def remove_sbc(name: str) -> str:
    """Remove an SBC and all its assignments from the lab inventory.

    Args:
        name: Name of the SBC to remove
    """
    manager = _get_manager()
    claim_err = _check_claim(manager, name, shared=False)
    if claim_err:
        return claim_err
    sbc = manager.get_sbc_by_name(name)
    if not sbc:
        return f"Error: SBC '{name}' not found"

    from labctl.core.models import ClaimConflict

    # The check above passed, so any claim is the caller's own: release it
    # (so the release is recorded; an expired one is just deleted) before
    # removing the board.
    claim = manager.get_active_claim(name)
    released = False
    if claim is not None and _caller_actor().holds(claim):
        from labctl.core.models import ClaimNotFoundError, NotClaimantError

        try:
            manager.release_claim(
                name,
                _get_session_id(),
                owner=_authenticated_user(),
                released_by=_get_agent_name(),
            )
            released = True
        except ClaimNotFoundError:
            pass  # expired or released meanwhile: nothing to release
        except NotClaimantError:  # lapsed, and someone else claimed it
            current = manager.get_active_claim(name)
            if current is not None:
                return _claimed_error(name, current)
    try:
        deleted = manager.delete_sbc(sbc.id)
    except ClaimConflict as exc:  # claimed by someone else since the check
        err = json.loads(_claimed_error(name, exc.claim))
        if released:
            err["message"] += "; your own claim on it was released first"
        return json.dumps(err)
    if deleted:
        result = f"Removed SBC: {name}"
        advisory = _claim_advisory(manager, name)
        return f"{result}\n\n{advisory}" if advisory else result
    return f"Failed to remove SBC: {name}"


def _without_default(schema: dict) -> None:
    schema.pop("default", None)


# An optional text argument for which "" says something of its own (clear the
# field, send no bytes), so leaving it out must stay distinguishable: exactly
# ``str`` like every other one (D023), but None when left out. The published
# schema doesn't show that default, as a null sent for it is refused.
_TextOrOmittedArg = Annotated[str, Field(json_schema_extra=_without_default)]


@mcp.tool(annotations=TOOL_ANNOTATIONS["update_sbc"])
@_with_mcp_activity
def update_sbc(
    name: str,
    rename: str = "",
    project: _TextOrOmittedArg = None,
    description: _TextOrOmittedArg = None,
    ssh_user: str = "",
    status: str = "",
    custody_ack_required: Optional[StrictBool] = None,
) -> str:
    """Update an SBC's properties.

    Args:
        name: Current name of the SBC
        rename: New name for the SBC (optional)
        project: New project name (optional; "" clears it)
        description: New description (optional; "" clears it)
        ssh_user: New SSH username (optional)
        status: New status: unknown, online, offline, booting, error (optional)
        custody_ack_required: true: once the board's last release said
            functional "no", claim_sbc refuses a claim without
            acknowledge_nonfunctional=true; false: never (the default for
            a new board). Omit (or null) to leave it (optional). A JSON
            boolean only: a string ("true", "on") or a number is refused
            and nothing is changed.
    """
    from labctl.core.models import Status

    # Over MCP the SDK refuses a non-boolean first (StrictBool); this
    # guards a direct call of the function.
    if custody_ack_required is not None and not isinstance(custody_ack_required, bool):
        return json.dumps(
            {
                "error": "invalid_custody_ack_required",
                "message": (
                    "custody_ack_required must be true or false. Nothing "
                    "was changed."
                ),
            }
        )
    manager = _get_manager()
    sbc = manager.get_sbc_by_name(name)
    if not sbc:
        return f"Error: SBC '{name}' not found"
    try:
        status_enum = Status(status) if status else None
    except ValueError:  # before the claim check, which heartbeats
        valid = ", ".join(s.value for s in Status)
        return f"Error: status must be one of {valid}; got {status!r}"
    claim_err = _check_claim(manager, name, shared=False)
    if claim_err:
        return claim_err

    try:
        updated = manager.update_sbc(
            sbc.id,
            name=rename or None,
            project=project,
            description=description,
            ssh_user=ssh_user or None,
            status=status_enum,
            custody_ack_required=custody_ack_required,
        )
        return json.dumps({"updated": _sbc_to_dict(updated)}, indent=2)
    except Exception as e:
        return f"Error: {e}"


@mcp.tool(annotations=TOOL_ANNOTATIONS["assign_serial_port"])
@_with_mcp_activity
def assign_serial_port(
    sbc_name: str,
    port_type: str,
    device: str,
    alias: str = "",
    baud_rate: int = 115200,
) -> str:
    """Assign a serial port to an SBC.

    The ser2net TCP port is chosen automatically: one above the highest in
    use, and at least the lab's serial.base_tcp_port. The reply names it.

    Args:
        sbc_name: Name of the SBC
        port_type: Type of port: console, jtag, or debug
        device: Device path (e.g., /dev/lab/port-1)
        alias: Human-friendly name for this connection (e.g., jetson-console)
        baud_rate: Baud rate (default: 115200)
    """
    from labctl.core.models import PortType

    manager = _get_manager()
    sbc = manager.get_sbc_by_name(sbc_name)
    if not sbc:
        return f"Error: SBC '{sbc_name}' not found"
    # The own-board check heartbeats, so it runs last: a refused call
    # mustn't extend the caller's claim.
    try:
        port_kind = PortType(port_type)
    except ValueError as e:  # before the claim check, which heartbeats
        return f"Error: {e}"
    claim_err = _check_shared_hardware(
        manager, sbc_name, serial_device_path=device
    ) or _check_claim(manager, sbc_name, shared=False)
    if claim_err:
        return claim_err

    try:
        port = manager.assign_serial_port(
            sbc_id=sbc.id,
            port_type=port_kind,
            device_path=device,
            baud_rate=baud_rate,
            alias=alias or None,
        )
        return (
            f"Assigned {port_type} port to {sbc_name}: {device} (tcp:{port.tcp_port})"
        )
    except (ValueError, KeyError) as e:
        return f"Error: {e}"


@mcp.tool(annotations=TOOL_ANNOTATIONS["assign_power_plug"])
@_with_mcp_activity
def assign_power_plug(
    sbc_name: str,
    plug_type: str,
    address: str,
    index: int = 1,
) -> str:
    """Assign a smart power plug to an SBC for remote power control.

    Args:
        sbc_name: Name of the SBC
        plug_type: Type of plug: tasmota, kasa, or shelly
        address: IP address or hostname of the plug
        index: Outlet index for multi-outlet strips (default: 1)
    """
    from labctl.core.models import PlugType

    manager = _get_manager()
    sbc = manager.get_sbc_by_name(sbc_name)
    if not sbc:
        return f"Error: SBC '{sbc_name}' not found"
    if index < 1:  # Tasmota's Power0 switches every relay on the device
        return f"Error: Plug index must be 1 or more, got {index}"
    try:
        plug_kind = PlugType(plug_type)
    except ValueError as e:  # before the claim check, which heartbeats
        return f"Error: {e}"
    claim_err = _check_shared_hardware(
        manager, sbc_name, plug=(plug_type, address, index)
    ) or _check_claim(manager, sbc_name, shared=False)
    if claim_err:
        return claim_err

    try:
        plug = manager.assign_power_plug(
            sbc_id=sbc.id,
            plug_type=plug_kind,
            address=address,
            plug_index=index,
        )
        idx = f"[{plug.plug_index}]" if plug.plug_index > 1 else ""
        return f"Assigned {plug_type} plug to {sbc_name}: {address}{idx}"
    except (ValueError, KeyError) as e:
        return f"Error: {e}"


@mcp.tool(annotations=TOOL_ANNOTATIONS["set_network_address"])
@_with_mcp_activity
def set_network_address(
    sbc_name: str,
    address_type: str,
    ip_address: str,
    mac: str = "",
    hostname: str = "",
) -> str:
    """Set a network address for an SBC (used for ping health checks).

    Args:
        sbc_name: Name of the SBC
        address_type: Type of connection: ethernet or wifi
        ip_address: IP address (e.g., 192.168.1.100)
        mac: MAC address (optional)
        hostname: Hostname (optional)
    """
    from labctl.core.models import AddressType

    manager = _get_manager()
    sbc = manager.get_sbc_by_name(sbc_name)
    if not sbc:
        return f"Error: SBC '{sbc_name}' not found"
    claim_err = _check_claim(manager, sbc_name, shared=False)
    if claim_err:
        return claim_err

    try:
        addr = manager.set_network_address(
            sbc_id=sbc.id,
            address_type=AddressType(address_type),
            ip_address=ip_address,
            mac_address=mac or None,
            hostname=hostname or None,
        )
        return f"Set {address_type} address for {sbc_name}: {addr.ip_address}"
    except (ValueError, KeyError) as e:
        return f"Error: {e}"


# ---------------------------------------------------------------------------
# Remove / Unassign Tools
# ---------------------------------------------------------------------------


@mcp.tool(annotations=TOOL_ANNOTATIONS["remove_serial_port"])
@_with_mcp_activity
def remove_serial_port(sbc_name: str, port_type: str = "console") -> str:
    """Remove a serial port assignment from an SBC.

    Args:
        sbc_name: Name of the SBC
        port_type: Type of port to remove: console, jtag, or debug
    """
    from labctl.core.models import PortType

    manager = _get_manager()
    sbc = manager.get_sbc_by_name(sbc_name)
    if not sbc:
        return f"Error: SBC '{sbc_name}' not found"
    claim_err = _check_claim(manager, sbc_name, shared=False)
    if claim_err:
        return claim_err

    try:
        if manager.remove_serial_port(sbc.id, PortType(port_type)):
            return f"Removed {port_type} port from {sbc_name}"
        return f"No {port_type} port assigned to {sbc_name}"
    except (ValueError, KeyError) as e:
        return f"Error: {e}"


@mcp.tool(annotations=TOOL_ANNOTATIONS["remove_network_address"])
@_with_mcp_activity
def remove_network_address(sbc_name: str, address_type: str = "ethernet") -> str:
    """Remove a network address from an SBC.

    Args:
        sbc_name: Name of the SBC
        address_type: Type of address to remove: ethernet or wifi
    """
    from labctl.core.models import AddressType

    manager = _get_manager()
    sbc = manager.get_sbc_by_name(sbc_name)
    if not sbc:
        return f"Error: SBC '{sbc_name}' not found"
    claim_err = _check_claim(manager, sbc_name, shared=False)
    if claim_err:
        return claim_err

    try:
        if manager.remove_network_address(sbc.id, AddressType(address_type)):
            return f"Removed {address_type} address from {sbc_name}"
        return f"No {address_type} address assigned to {sbc_name}"
    except (ValueError, KeyError) as e:
        return f"Error: {e}"


@mcp.tool(annotations=TOOL_ANNOTATIONS["remove_power_plug"])
@_with_mcp_activity
def remove_power_plug(sbc_name: str) -> str:
    """Remove power plug assignment from an SBC.

    Args:
        sbc_name: Name of the SBC
    """
    manager = _get_manager()
    sbc = manager.get_sbc_by_name(sbc_name)
    if not sbc:
        return f"Error: SBC '{sbc_name}' not found"
    claim_err = _check_claim(manager, sbc_name, shared=False)
    if claim_err:
        return claim_err

    if manager.remove_power_plug(sbc.id):
        return f"Removed power plug from {sbc_name}"
    return f"No power plug assigned to {sbc_name}"


# ---------------------------------------------------------------------------
# Serial Device CRUD Tools
# ---------------------------------------------------------------------------


@mcp.tool(annotations=TOOL_ANNOTATIONS["add_serial_device"])
@_with_mcp_activity
def add_serial_device(
    name: str,
    usb_path: str,
    vendor: str = "",
    model: str = "",
    serial_number: str = "",
) -> str:
    """Register a USB-serial adapter.

    Args:
        name: Friendly name for the device (e.g., port-1)
        usb_path: USB bus path (e.g., 1-10.1.3)
        vendor: Manufacturer (optional)
        model: Device model (optional)
        serial_number: Device serial number (optional)
    """
    manager = _get_manager()
    try:
        device = manager.create_serial_device(
            name=name,
            usb_path=usb_path,
            vendor=vendor or None,
            model=model or None,
            serial_number=serial_number or None,
        )
        return f"Registered serial device: {device.name} (usb: {device.usb_path})"
    except Exception as e:
        return f"Error: {e}"


@mcp.tool(annotations=TOOL_ANNOTATIONS["remove_serial_device"])
@_with_mcp_activity
def remove_serial_device(name: str) -> str:
    """Unregister a USB-serial adapter.

    Refused while a board someone else has claimed has a port on the
    adapter, by any path that reaches it (its /dev/lab/<name> link, its
    registration, or a path resolving to the same device node).

    Args:
        name: Name of the serial device to remove
    """
    manager = _get_manager()
    device = manager.get_serial_device_by_name(name)
    if not device:
        return f"Error: Serial device '{name}' not found"
    boards = manager.sbcs_sharing_hardware(
        serial_device_path=f"/dev/lab/{device.name}", serial_device_id=device.id
    )
    claim_err = _check_claims_of(manager, boards)
    if claim_err:
        return claim_err

    try:
        manager.delete_serial_device(device.id)
        return f"Removed serial device: {name}"
    except ValueError as e:
        return f"Error: {e}"


# ---------------------------------------------------------------------------
# SDWire Device CRUD Tools
# ---------------------------------------------------------------------------


@mcp.tool(annotations=TOOL_ANNOTATIONS["sdwire_add"])
@_with_mcp_activity
def sdwire_add(
    name: str,
    serial_number: str,
    device_type: str = "sdwirec",
) -> str:
    """Register an SDWire SD card multiplexer device.

    Args:
        name: Friendly name (e.g., pi5-sdwire)
        serial_number: Device serial number from discovery
        device_type: Type: sdwirec (Realtek) or sdwire (FTDI legacy)
    """
    manager = _get_manager()
    try:
        device = manager.create_sdwire_device(
            name=name,
            serial_number=serial_number,
            device_type=device_type,
        )
        return f"Registered SDWire device: {device.name} ({device.serial_number})"
    except Exception as e:
        return f"Error: {e}"


@mcp.tool(annotations=TOOL_ANNOTATIONS["sdwire_remove"])
@_with_mcp_activity
def sdwire_remove(name: str) -> str:
    """Unregister an SDWire device.

    Args:
        name: Name of the SDWire device to remove
    """
    manager = _get_manager()
    device = manager.get_sdwire_device_by_name(name)
    if not device:
        return f"Error: SDWire device '{name}' not found"

    try:
        manager.delete_sdwire_device(device.id)
        return f"Removed SDWire device: {name}"
    except ValueError as e:
        return f"Error: {e}"


@mcp.tool(annotations=TOOL_ANNOTATIONS["sdwire_assign"])
@_with_mcp_activity
def sdwire_assign(sbc_name: str, device_name: str) -> str:
    """Assign an SDWire device to an SBC.

    Args:
        sbc_name: Name of the SBC
        device_name: Name of the SDWire device
    """
    manager = _get_manager()
    sbc = manager.get_sbc_by_name(sbc_name)
    if not sbc:
        return f"Error: SBC '{sbc_name}' not found"
    device = manager.get_sdwire_device_by_name(device_name)
    if not device:
        return f"Error: SDWire device '{device_name}' not found"
    claim_err = _check_shared_hardware(
        manager, sbc_name, sdwire_device_id=device.id
    ) or _check_claim(manager, sbc_name, shared=False)
    if claim_err:
        return claim_err

    try:
        manager.assign_sdwire(sbc.id, device.id)
        return f"Assigned SDWire '{device_name}' to {sbc_name}"
    except ValueError as e:
        return f"Error: {e}"


@mcp.tool(annotations=TOOL_ANNOTATIONS["sdwire_unassign"])
@_with_mcp_activity
def sdwire_unassign(sbc_name: str) -> str:
    """Remove SDWire assignment from an SBC.

    Args:
        sbc_name: Name of the SBC
    """
    manager = _get_manager()
    sbc = manager.get_sbc_by_name(sbc_name)
    if not sbc:
        return f"Error: SBC '{sbc_name}' not found"
    claim_err = _check_claim(manager, sbc_name, shared=False)
    if claim_err:
        return claim_err

    if manager.unassign_sdwire(sbc.id):
        return f"Removed SDWire assignment from {sbc_name}"
    return f"No SDWire assigned to {sbc_name}"


@mcp.tool(annotations=TOOL_ANNOTATIONS["sdwire_discover"])
@_with_mcp_activity
def sdwire_discover() -> str:
    """Discover connected SDWire devices.

    Scans for both SDWireC (Realtek) and legacy SDWire (FTDI) devices.
    Returns device serial numbers and types for registration.
    """
    try:
        from labctl.sdwire.controller import discover_sdwire_devices

        devices = discover_sdwire_devices()
        if not devices:
            return "No SDWire devices found"
        return json.dumps(devices, indent=2)
    except RuntimeError as e:
        return f"Error: {e}"


@mcp.tool(annotations=TOOL_ANNOTATIONS["serial_discover"])
@_with_mcp_activity
def serial_discover() -> str:
    """Discover connected USB-serial adapters.

    Scans for ttyUSB and ttyACM devices and returns their USB paths,
    vendor, model, and serial number for registration.
    """
    try:
        from labctl.serial.udev import discover_usb_serial

        devices = discover_usb_serial()
        if not devices:
            return "No USB-serial devices found"
        return json.dumps(devices, indent=2)
    except Exception as e:
        return f"Error: {e}"


@mcp.resource("lab://sdwire-devices")
def list_sdwire_devices() -> str:
    """List all registered SDWire SD card multiplexer devices."""
    manager = _get_manager()
    devices = manager.list_sdwire_devices()
    sbcs = manager.list_sbcs()
    assigned = {}
    for sbc in sbcs:
        if sbc.sdwire:
            assigned[sbc.sdwire.id] = sbc.name
    return json.dumps(
        [
            {
                "name": d.name,
                "serial_number": d.serial_number,
                "assigned_to": assigned.get(d.id),
            }
            for d in devices
        ],
        indent=2,
    )


@mcp.tool(annotations=TOOL_ANNOTATIONS["sdwire_list"])
@_with_mcp_read_activity
def sdwire_list() -> str:
    """List registered SDWire devices and the SBC each is assigned to
    (read-only). sdwire_discover scans for the connected ones."""
    return list_sdwire_devices()


@mcp.tool(annotations=TOOL_ANNOTATIONS["sdwire_to_dut"])
@_with_mcp_activity
def sdwire_to_dut(sbc_name: str) -> str:
    """Switch an SBC's SD card to DUT mode (SBC boots from the SD card).

    Args:
        sbc_name: Name of the SBC with an assigned SDWire device
    """
    from labctl.sdwire import SDWireController

    manager = _get_manager()
    claim_err = _check_claim(manager, sbc_name, mutating=True)
    if claim_err:
        return claim_err
    sbc = manager.get_sbc_by_name(sbc_name)
    if not sbc:
        return f"Error: SBC '{sbc_name}' not found"
    if not sbc.sdwire:
        return f"Error: No SDWire assigned to '{sbc_name}'"

    try:
        ctrl = SDWireController(
            sbc.sdwire.serial_number, sbc.sdwire.device_type, sbc=sbc, db=manager.db
        )
        ctrl.switch_to_dut()
        result = f"SD card switched to DUT: {sbc_name}"
        advisory = _claim_advisory(manager, sbc_name)
        return f"{result}\n\n{advisory}" if advisory else result
    except RuntimeError as e:
        return f"Error: {e}"


@mcp.tool(annotations=TOOL_ANNOTATIONS["sdwire_to_host"])
@_with_mcp_activity
def sdwire_to_host(sbc_name: str, force: StrictBool = False) -> str:
    """Switch an SBC's SD card to host mode (dev machine can read/write the SD card).

    Proceeds only when the SBC's plug reports it off, to prevent SD card bus
    contention: it refuses when the plug reports it on, when the SBC has no
    power plug, or when its state can't be read or is unknown. Use
    force=True to override (e.g. the board is halted but the plug is on,
    or it has no plug and you know it is off).

    Args:
        sbc_name: Name of the SBC with an assigned SDWire device
        force: Override the power-off check
    """
    from labctl.sdwire import SDWireController

    manager = _get_manager()
    claim_err = _check_claim(manager, sbc_name, mutating=True)
    if claim_err:
        return claim_err
    sbc = manager.get_sbc_by_name(sbc_name)
    if not sbc:
        return f"Error: SBC '{sbc_name}' not found"
    if not sbc.sdwire:
        return f"Error: No SDWire assigned to '{sbc_name}'"

    guard_err = _sdwire_host_switch_guard_mcp(
        sbc_name, sbc, force=force, allow_force_override=True
    )
    if guard_err:
        return guard_err

    try:
        ctrl = SDWireController(
            sbc.sdwire.serial_number, sbc.sdwire.device_type, sbc=sbc, db=manager.db
        )
        ctrl.switch_to_host()
        # Wait until the card is actually readable, so a follow-up call
        # (e.g. sdwire_ls) sees it on the host instead of racing USB
        # enumeration / media detection.
        block_dev = ctrl.wait_for_host()
        msg = f"SD card switched to host: {sbc_name}"
        if block_dev:
            msg += f" (block device: {block_dev})"
        else:
            msg += " (warning: card not readable on the host within 10s)"
        advisory = _claim_advisory(manager, sbc_name)
        return f"{msg}\n\n{advisory}" if advisory else msg
    except RuntimeError as e:
        return f"Error: {e}"


@mcp.tool(annotations=TOOL_ANNOTATIONS["sdwire_update"])
@_with_mcp_activity
def sdwire_update(
    sbc_name: str,
    partition: int,
    copies: list[str] = [],
    renames: list[str] = [],
    deletes: list[str] = [],
    reboot: StrictBool = False,
    no_plug_ok: StrictBool = False,
) -> str:
    """Copy, rename, and/or delete files on a partition on an SBC's SD card.

    Atomic operation: powers the SBC off (refusing, writing nothing, if it
    can't be switched off; a board with no power plug is refused unless
    no_plug_ok=true), switches
    SD to host, mounts partition, performs operations (copies first, then
    renames, then deletes), unmounts, switches back to DUT. The SBC is left
    powered off unless reboot=true, which power cycles it (waiting the
    largest stored cycle delay among the boards on its plug outlet, each
    counting as 3 s if it has none). A claim you hold is kept alive while
    it writes; if it was lost meanwhile, or someone else has claimed the
    SBC or a board sharing its hardware, the SBC is left off even with
    reboot=true, and the result says why.

    Args:
        sbc_name: Name of the SBC with an assigned SDWire device
        partition: Partition number (e.g., 1 for the first partition)
        copies: List of "source:dest" pairs (dest is relative to partition root);
            a source is an uploaded image's bare name (see list_images) or an
            absolute host path inside mcp.allowed_read_paths
        renames: List of "oldname:newname" pairs (both relative to partition root)
        deletes: List of filenames to delete (relative to partition root)
        reboot: Power cycle the SBC after updating (default false: it
            stays off)
        no_plug_ok: The SBC has no power plug and you've made sure it is
            off: write the card anyway (refused otherwise). A board with a
            plug is always switched off first; a failed power-off still
            refuses.
    """
    import time

    from labctl.sdwire import SDWireController

    if not copies and not renames and not deletes:
        return "Error: At least one of copies, renames, or deletes is required"

    manager = _get_manager()
    claim_err = _check_claim(manager, sbc_name, mutating=True)
    if claim_err:
        return claim_err
    sbc = manager.get_sbc_by_name(sbc_name)
    if not sbc:
        return f"Error: SBC '{sbc_name}' not found"
    if not sbc.sdwire:
        return f"Error: No SDWire assigned to '{sbc_name}'"
    no_plug_err = _no_plug_refusal_mcp(sbc, no_plug_ok)
    if no_plug_err:
        return no_plug_err

    for spec in copies:
        if ":" not in spec:
            return f"Error: Invalid copy format '{spec}'. Use source:dest"

    # Parse rename pairs
    rename_pairs = []
    for spec in renames:
        if ":" not in spec:
            return f"Error: Invalid rename format '{spec}'. Use oldname:newname"
        old_name, new_name = spec.split(":", 1)
        rename_pairs.append((old_name, new_name))

    # Host copy sources must be in mcp.allowed_read_paths; they're opened
    # now (and read by descriptor later), before any power or mux change.
    file_pairs, source_names, path_err = _open_copy_sources(copies)
    if path_err:
        return path_err

    ctrl = SDWireController(
        sbc.sdwire.serial_number, sbc.sdwire.device_type, sbc=sbc, db=manager.db
    )
    keepalive = None

    try:
        # The relays and the cycle delay the reboot will need are checked
        # before the board is switched off, not after the card has been
        # written.
        reboot_delay = None
        if reboot and sbc.power_plug:
            from labctl.actuators.runtime import (
                ActuationError,
                board_cycle_delay,
                check_power_on,
            )

            try:
                reboot_delay = board_cycle_delay(manager, sbc)
                check_power_on(manager, sbc)
            except (ActuationError, ValueError) as e:
                return f"Error: {e}. Nothing changed."

        # The write can outlast the claim: keep the caller's claim alive
        # until the end, and reboot only if it is still held.
        keepalive = _claim_keepalive(manager, sbc_name).start()

        # The card must not leave a running board (bus contention):
        # nothing is written if the board can't be switched off.
        from labctl.sdwire.power_guard import (
            power_off_before_host_switch,
            refuse_busy_card,
        )

        try:
            refuse_busy_card(ctrl)  # before the board is powered off
            power_off_before_host_switch(manager, sbc, no_plug_ok=no_plug_ok)
        except RuntimeError as e:
            return f"Error: {e}."

        ctrl.switch_to_host()
        time.sleep(2)

        result = ctrl.update_files(
            partition,
            file_pairs,
            renames=rename_pairs or None,
            deletes=list(deletes) or None,
            source_names=source_names or None,
        )

        ctrl.switch_to_dut()

        parts = []
        if result["copied"]:
            parts.append(f"Copied: {', '.join(result['copied'])}")
        if result["renamed"]:
            parts.append(f"Renamed: {', '.join(result['renamed'])}")
        if result["deleted"]:
            parts.append(f"Deleted: {', '.join(result['deleted'])}")
        summary = f"Partition {partition}: {'; '.join(parts)}"

        stop_reason = keepalive.checkpoint() if reboot and sbc.power_plug else None
        if stop_reason:
            summary = (
                f"{summary}. {_left_off_text(sbc_name, stop_reason, 'power cycled')}"
            )
        elif reboot and sbc.power_plug:
            from labctl.actuators.runtime import (
                ActuationError,
                power_cycle_with_bindings,
            )
            from labctl.power import PowerController

            power_ctrl = PowerController.from_plug(sbc.power_plug)
            try:
                ok = power_cycle_with_bindings(manager, sbc, power_ctrl, reboot_delay)
                failure = None if ok else f"power_on failed on {sbc_name!r}"
            except (ActuationError, RuntimeError) as e:
                failure = str(e)
            if failure is None:
                summary += f". Power cycled {sbc_name}."
            else:
                summary = (
                    f"Error: power cycle failed and {sbc_name} may be off: "
                    f"{failure}. ({summary}, done.)"
                )

        advisory = _claim_advisory(manager, sbc_name)
        return f"{summary}\n\n{advisory}" if advisory else summary
    except RuntimeError as e:
        if not getattr(e, "writer_stopped", True):
            # `sync` may still be flushing the card (#71): keep the claim.
            note, handed_over = _hold_while_writing(e, keepalive, sbc_name)
            if handed_over:
                keepalive = None
            return f"Error: {e}. {note}."
        from labctl.sdwire.writer import CardWriteError

        if isinstance(e, CardWriteError):
            # umount/sync stopped: the partition may still be mounted.
            return (
                f"Error: {e}. The SD card stays on the host (its partition may "
                "still be mounted there); check it, then sdwire_to_dut."
            )
        return f"Error: {e}"
    finally:
        if keepalive is not None:
            keepalive.stop()
        _close_fds(file_pairs)


@mcp.tool(annotations=TOOL_ANNOTATIONS["sdwire_ls"])
@_with_mcp_activity
def sdwire_ls(
    sbc_name: str,
    partition: int,
    path: str = "/",
    recursive: StrictBool = False,
    max_entries: int = 1000,
) -> str:
    """List directory contents on an SBC SD card partition.

    The partition is mounted read-only. A card already on the host is read
    in place and left there. A card on the DUT is switched to the host and
    back only when the SBC is known to be powered off; otherwise the call
    refuses with error "powered_on" or "power_unknown" (no power plug, or
    its state can't be read) and nothing is switched.

    Returns JSON with "entries" and "truncated"; errors are JSON with
    "error" and "message".

    Args:
        sbc_name: Name of the SBC with an assigned SDWire device
        partition: Partition number (e.g., 1 for the first partition)
        path: Directory on the partition (default: "/")
        recursive: List subdirectories too (default: false)
        max_entries: Stop after this many entries, setting "truncated"
            (default: 1000)
    """
    from labctl.sdwire import SDWireController

    manager = _get_manager()
    claim_err = _check_claim(manager, sbc_name, mutating=True)
    if claim_err:
        return claim_err
    sbc = manager.get_sbc_by_name(sbc_name)
    if not sbc:
        return _sdwire_read_error("sbc_not_found", f"SBC '{sbc_name}' not found")
    if not sbc.sdwire:
        return _sdwire_read_error("no_sdwire", f"No SDWire assigned to '{sbc_name}'")
    # A read: not recorded (its host round trip restores the card).
    ctrl = SDWireController(sbc.sdwire.serial_number, sbc.sdwire.device_type)
    needs_switch, refusal = _sdwire_read_access(sbc_name, sbc, ctrl)
    if refusal:
        return refusal
    host_switched = False
    card_held = False  # a cut-short umount: never switch the card back
    keepalive_handed = False
    from labctl.sdwire.writer import BUSY, CardWriteError

    # Renews the caller's claim while the card is held, and past the call
    # for an umount that couldn't be confirmed stopped (#71).
    keepalive = _claim_keepalive(manager, sbc_name).start()

    cleanup_error: RuntimeError | None = None
    response: str

    try:
        if needs_switch:
            ctrl.switch_to_host()
            host_switched = True
            ctrl.wait_for_host()
        result = ctrl.list_files(
            partition=partition,
            path=path,
            recursive=recursive,
            max_entries=max_entries,
        )
        payload = {
            "sbc_name": sbc_name,
            "partition": partition,
            "path": path,
            "claim_advisory": _structured_claim_advisory(manager, sbc_name),
            **result,
        }
        response = json.dumps(payload)
    except FileNotFoundError:
        response = _sdwire_read_error("path_not_found", f"Path not found: {path}")
    except PermissionError:
        response = _sdwire_read_error("permission_denied", f"Permission denied: {path}")
    except NotADirectoryError:
        response = _sdwire_read_error("not_a_directory", f"Not a directory: {path}")
    except CardWriteError as e:  # a bounded umount cut short (#71)
        if e.kind == BUSY:
            response = _sdwire_read_error("read_failed", str(e))
        else:
            card_held = True
            response, keepalive_handed = _card_held_read_error(e, keepalive, sbc_name)
    except RuntimeError as e:
        msg = str(e)
        if "Failed to mount" in msg:
            response = _sdwire_read_error("fs_unsupported", msg)
        else:
            response = _sdwire_read_error("read_failed", msg)
    finally:
        try:
            if host_switched and not card_held:
                try:
                    ctrl.switch_to_dut()
                except RuntimeError as e:
                    cleanup_error = e
        finally:
            if not keepalive_handed:
                keepalive.stop()

    if cleanup_error:
        return _sdwire_read_error(
            "cleanup_failed",
            f"Failed to restore SD card to DUT mode: {cleanup_error}",
            prior_response=json.loads(response),
        )
    return response


# Unstructured: the SDK would otherwise send the result twice (text and
# structured content), and mcp.max_read_mb counts one copy (#79 review 7).
@mcp.tool(annotations=TOOL_ANNOTATIONS["sdwire_cat"], structured_output=False)
@_with_mcp_activity
def sdwire_cat(
    sbc_name: str,
    partition: int,
    path: str,
    max_bytes: int | None = None,
    encoding: str = "text",
    offset: int = 0,
    length: int | None = None,
) -> str:
    """Read a file, or part of one, from an SBC SD card partition.

    The partition is mounted read-only and symlinks are not followed. A
    card already on the host is read in place and left there. A card on
    the DUT is switched to the host and back only when the SBC is known to
    be powered off; otherwise the call refuses with error "powered_on" or
    "power_unknown" (no power plug, or its state can't be read) and
    nothing is switched.

    One call reads at most max_bytes, and the content it returns can't go
    past the server's limit (mcp.max_read_mb, 4 MiB by default): a
    max_bytes over 3/4 of it with "text" or "base64" (3 MiB by default),
    or half with "hex", is lowered to that, and text that JSON-escapes
    past the limit anyway (mostly non-ASCII or control characters) is
    refused ("result_too_large"). Read a larger file in parts with offset
    and length, or compare it with sdwire_hash instead of reading it.

    Returns JSON with "content", "encoding", file metadata ("size" is the
    whole file's), "offset", "bytes_read", and "truncated" (true when the
    file goes on past what was returned). Errors are JSON with "error" and
    "message" (e.g. "size_limit_exceeded", "offset_out_of_range",
    "binary_content": retry with encoding="base64", which a range starting
    or ending inside a UTF-8 character also needs).

    Args:
        sbc_name: Name of the SBC with an assigned SDWire device
        partition: Partition number (e.g., 1 for the first partition)
        path: File on the partition
        max_bytes: Refuse to read more than this (default: 1 MiB, or
            length when that is larger; at most the server's limit for
            the encoding)
        encoding: "text" (UTF-8, the default), "base64" or "hex"
        offset: Byte to start at (default: 0)
        length: Bytes to read from offset (default: to the end of the
            file); at most max_bytes, fewer when the file ends first
    """
    from labctl.sdwire import SDWireController
    from labctl.sdwire.controller import (
        SDWireArgumentError,
        SDWireSymlinkError,
        validate_read_args,
    )

    manager = _get_manager()
    claim_err = _check_claim(manager, sbc_name, mutating=True)
    if claim_err:
        return claim_err
    # Arguments are checked before the card is touched.
    result_limit = _get_config().mcp.max_read_mb << 20
    cap = _sdwire_max_read_bytes(encoding, result_limit)
    requested_max_bytes = max_bytes
    if max_bytes is None:
        # The default never trips the limit, however low it is set. A
        # length over 1 MiB is the request: it needs no max_bytes too, up
        # to the limit (#79 review 5).
        wanted = _SDWIRE_DEFAULT_MAX_BYTES
        if length is not None:
            wanted = max(length, wanted)
        max_bytes = min(wanted, cap)
    elif max_bytes > cap:
        # A ceiling, not a request: lowering it keeps a generous max_bytes
        # working for files that fit (#79 review 4). One that doesn't is
        # refused with size_limit_exceeded, which names the limit.
        max_bytes = cap
    try:
        validate_read_args(max_bytes, encoding, offset, length)
    except SDWireArgumentError as e:
        if e.code != "size_limit_exceeded":
            return _sdwire_read_error(e.code, str(e))
        return _sdwire_size_error(
            str(e), encoding, result_limit, length, max_bytes, requested_max_bytes
        )
    sbc = manager.get_sbc_by_name(sbc_name)
    if not sbc:
        return _sdwire_read_error("sbc_not_found", f"SBC '{sbc_name}' not found")
    if not sbc.sdwire:
        return _sdwire_read_error("no_sdwire", f"No SDWire assigned to '{sbc_name}'")
    # A read: not recorded (its host round trip restores the card).
    ctrl = SDWireController(sbc.sdwire.serial_number, sbc.sdwire.device_type)
    needs_switch, refusal = _sdwire_read_access(sbc_name, sbc, ctrl)
    if refusal:
        return refusal
    host_switched = False
    card_held = False  # a cut-short umount: never switch the card back
    keepalive_handed = False
    from labctl.sdwire.writer import BUSY, CardWriteError

    cleanup_error: Exception | None = None
    response: str
    # Waiting for the card can take long: keep the caller's claim alive
    # from the switch until the card is back, as sdwire_hash does.
    keepalive = _claim_keepalive(manager, sbc_name).start()

    try:
        if needs_switch:
            ctrl.switch_to_host()
            host_switched = True
            ctrl.wait_for_host()
        result = ctrl.read_file(
            partition=partition,
            path=path,
            max_bytes=max_bytes,
            encoding=encoding,
            offset=offset,
            length=length,
        )
        payload = json.dumps(
            {
                "sbc_name": sbc_name,
                "partition": partition,
                "path": path,
                "claim_advisory": _structured_claim_advisory(manager, sbc_name),
                **result,
            }
        )
        # Measured as sent: the result string is itself a JSON string in
        # the JSON-RPC message, so its quotes and backslashes (every
        # escape from the first encoding) are escaped again there.
        sent = len(json.dumps(payload))
        if sent > result_limit + _SDWIRE_RESULT_SLACK:
            # Text JSON-escapes (non-ASCII as \uXXXX, control characters):
            # up to 7x what was read once sent.
            response = _sdwire_read_error(
                "result_too_large",
                f"The result is {sent} bytes as sent, over this server's "
                f"limit of {result_limit} (mcp.max_read_mb): the text "
                "escapes to more than it reads",
                suggestion=(
                    "Retry with encoding='base64' (max_bytes up to "
                    f"{_sdwire_max_read_bytes('base64', result_limit)}), or "
                    "read less at a time with offset and length"
                ),
            )
        else:
            response = payload
    except FileNotFoundError:
        response = _sdwire_read_error("path_not_found", f"Path not found: {path}")
    except PermissionError:
        response = _sdwire_read_error("permission_denied", f"Permission denied: {path}")
    except IsADirectoryError:
        response = _sdwire_read_error("not_a_file", f"Not a file: {path}")
    except SDWireArgumentError as e:
        if e.code == "size_limit_exceeded":
            response = _sdwire_size_error(
                str(e), encoding, result_limit, length, max_bytes, requested_max_bytes
            )
        else:
            response = _sdwire_read_error(e.code, str(e))
    except ValueError as e:
        if str(e) == "binary_content":
            response = _sdwire_read_error(
                "binary_content",
                _binary_content_message(path, offset, length),
                suggestion="Retry with encoding='base64'",
            )
        else:
            response = _sdwire_read_error("read_failed", str(e))
    except SDWireSymlinkError as e:
        response = _sdwire_read_error(
            "not_a_file",
            f"Refusing to follow symlink: {path}",
            symlink_target=e.target,
        )
    except CardWriteError as e:  # a bounded umount cut short (#71)
        if e.kind == BUSY:
            response = _sdwire_read_error("read_failed", str(e))
        else:
            card_held = True
            response, keepalive_handed = _card_held_read_error(e, keepalive, sbc_name)
    except RuntimeError as e:
        msg = str(e)
        if "Failed to mount" in msg:
            response = _sdwire_read_error("fs_unsupported", msg)
        else:
            response = _sdwire_read_error("read_failed", msg)
    except OSError as e:  # e.g. EIO from the card reader
        response = _sdwire_read_error("read_failed", f"Read failed: {path}: {e}")
    finally:
        # stop() runs whatever the switch back raises: left running, the
        # keepalive would renew the claim until the server stopped (#79
        # review 6). A USBError from the sdwire library (an OSError) is a
        # failed restore like a RuntimeError, so the caller hears that the
        # card is still on the host (#79 review 8).
        try:
            if host_switched and not card_held:
                try:
                    ctrl.switch_to_dut()
                except (RuntimeError, OSError) as e:
                    cleanup_error = e
        finally:
            if not keepalive_handed:
                keepalive.stop()

    if cleanup_error:
        return _sdwire_read_error(
            "cleanup_failed",
            f"Failed to restore SD card to DUT mode: {cleanup_error}",
            prior_response=json.loads(response),
        )
    return response


@mcp.tool(annotations=TOOL_ANNOTATIONS["sdwire_hash"])
@_with_mcp_activity
def sdwire_hash(
    sbc_name: str,
    partition: int,
    path: str,
    algorithm: str = "sha256",
    offset: int = 0,
    length: int | None = None,
) -> str:
    """Hash a file, or a byte range of one, on an SBC SD card partition.

    Computed on the lab host, so a file of any size can be compared (e.g.
    before and after a test, to show it didn't change) without reading it
    through sdwire_cat. Same card handling as sdwire_cat: the partition is
    mounted read-only, symlinks are not followed, a card already on the
    host is hashed in place and left there, and a card on the DUT is
    switched to the host and back only when the SBC is known to be powered
    off; otherwise the call refuses with error "powered_on" or
    "power_unknown" and nothing is switched.

    Returns JSON with "algorithm", "digest" (lowercase hex; crc32 as 8
    digits), "offset", "bytes_hashed" (fewer than length when the file
    ends first), file metadata ("size", "mtime", "mode") as it was after
    hashing, and "changed": true when the file's size or mtime changed
    while it was hashed (the digest then covers neither version reliably:
    hash it again). Errors are JSON with "error" and "message"
    ("algorithm_unavailable": the host's
    Python can't compute it, e.g. md5 in FIPS mode; use sha256). Your
    claim on the board is kept alive while it runs.
    Like every tool here it holds the server's hardware lock, so other
    tool calls wait until it finishes: a multi-GB file over a slow reader
    takes minutes (hash a range with offset/length to keep it short).

    Args:
        sbc_name: Name of the SBC with an assigned SDWire device
        partition: Partition number (e.g., 1 for the first partition)
        path: File on the partition
        algorithm: "sha256" (the default), "sha1", "sha512", "md5" or
            "crc32"
        offset: Byte to start at (default: 0)
        length: Bytes to hash from offset (default: to the end of the file)
    """
    from labctl.sdwire import SDWireController
    from labctl.sdwire.controller import (
        SDWireArgumentError,
        SDWireSymlinkError,
        validate_hash_args,
    )

    manager = _get_manager()
    claim_err = _check_claim(manager, sbc_name, mutating=True)
    if claim_err:
        return claim_err
    try:
        validate_hash_args(algorithm, offset, length)
    except SDWireArgumentError as e:
        return _sdwire_read_error(e.code, str(e))
    sbc = manager.get_sbc_by_name(sbc_name)
    if not sbc:
        return _sdwire_read_error("sbc_not_found", f"SBC '{sbc_name}' not found")
    if not sbc.sdwire:
        return _sdwire_read_error("no_sdwire", f"No SDWire assigned to '{sbc_name}'")
    # A read: not recorded (its host round trip restores the card).
    ctrl = SDWireController(sbc.sdwire.serial_number, sbc.sdwire.device_type)
    needs_switch, refusal = _sdwire_read_access(sbc_name, sbc, ctrl)
    if refusal:
        return refusal
    host_switched = False
    card_held = False  # a cut-short umount: never switch the card back
    keepalive_handed = False
    from labctl.sdwire.writer import BUSY, CardWriteError

    cleanup_error: Exception | None = None
    response: str
    # A large file can take minutes, and the wait for the card more: keep
    # the caller's claim alive from the switch until the card is back. A
    # claim that lapses anyway doesn't void the digest; the claim
    # warnings in the result report it.
    keepalive = _claim_keepalive(manager, sbc_name).start()

    try:
        if needs_switch:
            ctrl.switch_to_host()
            host_switched = True
            ctrl.wait_for_host()
        result = ctrl.hash_file(
            partition=partition,
            path=path,
            algorithm=algorithm,
            offset=offset,
            length=length,
        )
        response = json.dumps(
            {
                "sbc_name": sbc_name,
                "partition": partition,
                "path": path,
                "claim_advisory": _structured_claim_advisory(manager, sbc_name),
                **result,
            }
        )
    except FileNotFoundError:
        response = _sdwire_read_error("path_not_found", f"Path not found: {path}")
    except PermissionError:
        response = _sdwire_read_error("permission_denied", f"Permission denied: {path}")
    except IsADirectoryError:
        response = _sdwire_read_error("not_a_file", f"Not a file: {path}")
    except SDWireArgumentError as e:
        response = _sdwire_read_error(e.code, str(e))
    except SDWireSymlinkError as e:
        response = _sdwire_read_error(
            "not_a_file",
            f"Refusing to follow symlink: {path}",
            symlink_target=e.target,
        )
    except CardWriteError as e:  # a bounded umount cut short (#71)
        if e.kind == BUSY:
            response = _sdwire_read_error("read_failed", str(e))
        else:
            card_held = True
            response, keepalive_handed = _card_held_read_error(e, keepalive, sbc_name)
    except RuntimeError as e:
        msg = str(e)
        if "Failed to mount" in msg:
            response = _sdwire_read_error("fs_unsupported", msg)
        else:
            response = _sdwire_read_error("read_failed", msg)
    except OSError as e:  # e.g. EIO from the card reader
        response = _sdwire_read_error("read_failed", f"Read failed: {path}: {e}")
    finally:
        # stop() runs whatever the switch back raises: left running, the
        # keepalive would renew the claim until the server stopped (#79
        # review 6). A USBError from the sdwire library (an OSError) is a
        # failed restore like a RuntimeError, so the caller hears that the
        # card is still on the host (#79 review 8).
        try:
            if host_switched and not card_held:
                try:
                    ctrl.switch_to_dut()
                except (RuntimeError, OSError) as e:
                    cleanup_error = e
        finally:
            if not keepalive_handed:
                keepalive.stop()

    if cleanup_error:
        return _sdwire_read_error(
            "cleanup_failed",
            f"Failed to restore SD card to DUT mode: {cleanup_error}",
            prior_response=json.loads(response),
        )
    return response


@mcp.tool(annotations=TOOL_ANNOTATIONS["sdwire_info"])
@_with_mcp_activity
def sdwire_info(sbc_name: str) -> str:
    """Return partition-table and filesystem metadata for an SBC SD card.

    Reads the partition table (parted); nothing is mounted. A card already
    on the host is read in place and left there. A card on the DUT is
    switched to the host and back only when the SBC is known to be powered
    off; otherwise the call refuses with error "powered_on" or
    "power_unknown" (no power plug, or its state can't be read) and nothing
    is switched. Errors are JSON with "error" and "message".

    Args:
        sbc_name: Name of the SBC with an assigned SDWire device
    """
    from labctl.sdwire import SDWireController

    manager = _get_manager()
    claim_err = _check_claim(manager, sbc_name, mutating=True)
    if claim_err:
        return claim_err
    sbc = manager.get_sbc_by_name(sbc_name)
    if not sbc:
        return _sdwire_read_error("sbc_not_found", f"SBC '{sbc_name}' not found")
    if not sbc.sdwire:
        return _sdwire_read_error("no_sdwire", f"No SDWire assigned to '{sbc_name}'")
    # A read: not recorded (its host round trip restores the card).
    ctrl = SDWireController(sbc.sdwire.serial_number, sbc.sdwire.device_type)
    needs_switch, refusal = _sdwire_read_access(sbc_name, sbc, ctrl)
    if refusal:
        return refusal
    host_switched = False
    cleanup_error: RuntimeError | None = None
    response: str

    try:
        if needs_switch:
            ctrl.switch_to_host()
            host_switched = True
            ctrl.wait_for_host()
        result = ctrl.get_disk_info()
        payload = json.dumps(
            {
                "sbc_name": sbc_name,
                "claim_advisory": _structured_claim_advisory(manager, sbc_name),
                **result,
            }
        )
        response = payload
    except RuntimeError as e:
        response = _sdwire_read_error("read_failed", str(e))
    finally:
        if host_switched:
            try:
                ctrl.switch_to_dut()
            except RuntimeError as e:
                cleanup_error = e

    if cleanup_error:
        return _sdwire_read_error(
            "cleanup_failed",
            f"Failed to restore SD card to DUT mode: {cleanup_error}",
            prior_response=json.loads(response),
        )
    return response


@mcp.tool(annotations=TOOL_ANNOTATIONS["flash_image"])
@_with_mcp_activity
def flash_image(
    sbc_name: str,
    image_path: str,
    reboot: StrictBool = False,
    post_flash_copies: list[str] = [],
    no_plug_ok: StrictBool = False,
    timeout: int | None = None,
    stall_timeout: int = 90,
) -> str:
    """Flash a raw disk image to an SBC's SD card via SDWire.

    Supports .img, .img.xz, and .img.gz formats. Includes safety checks:
    verifies block device size, ensures no partitions are mounted, and
    resolves the device from SDWire config (never accepts raw /dev paths).

    Powers the SBC off first (refusing, writing nothing, if it can't be
    switched off; a board with no power plug is refused unless
    no_plug_ok=true) and leaves it off unless reboot=true. A claim you
    hold is kept alive while it writes; if it was lost meanwhile, or
    someone else has claimed the board or a board sharing its hardware,
    the board is left off even with reboot=true, and the result says why.

    The write is stopped when it takes longer than timeout, or when the
    card takes no data for stall_timeout seconds (a failing card): the
    error then says "timed out after Ns, and was stopped" or "stalled (no
    progress for Ns), and was stopped". If dd can't be confirmed stopped
    (it is stuck in a write), the error says "could not be confirmed
    stopped" and "the card may still be being written; don't switch or
    pull it": the card stays on the host, and a claim you hold is renewed
    until the write has ended.

    Args:
        sbc_name: Name of the SBC with an assigned SDWire device
        image_path: The image (.img, .img.xz, .img.gz): an uploaded image's
            bare name (see list_images), or an absolute host path inside
            mcp.allowed_read_paths
        reboot: Power on the SBC after flashing (default false: it stays
            off)
        post_flash_copies: Optional "source:dest" pairs to copy to boot partition after flash;
            sources as for image_path
        no_plug_ok: The SBC has no power plug and you've made sure it is
            off: write the card anyway (refused otherwise). A board with a
            plug is always switched off first; a failed power-off still
            refuses.
        timeout: Most seconds the write may take (default: 600 plus 1 s
            per MiB of image, 8 s per MiB of a .xz/.gz file, at least 1800)
        stall_timeout: Stop the write when the card has taken no data for
            this many seconds (default 90)
    """  # noqa: E501
    import time as time_mod

    from labctl.sdwire import SDWireController

    if timeout is not None and timeout <= 0:
        return "Error: timeout must be a positive number of seconds"
    if stall_timeout <= 0:
        return "Error: stall_timeout must be a positive number of seconds"

    manager = _get_manager()
    claim_err = _check_claim(manager, sbc_name, mutating=True)
    if claim_err:
        return claim_err
    sbc = manager.get_sbc_by_name(sbc_name)
    if not sbc:
        return f"Error: SBC '{sbc_name}' not found"
    if not sbc.sdwire:
        return f"Error: No SDWire assigned to '{sbc_name}'"
    no_plug_err = _no_plug_refusal_mcp(sbc, no_plug_ok)
    if no_plug_err:
        return no_plug_err

    # Host paths must be in mcp.allowed_read_paths. Checked and opened
    # before powering off or switching the mux, so a refusal touches
    # nothing; the data is then read from these descriptors, never by path.
    image_fd, path_err = _open_host_read(image_path)
    if path_err:
        return path_err
    post_flash_pairs, post_flash_names, path_err = _open_copy_sources(post_flash_copies)
    if path_err:
        os.close(image_fd)
        return path_err

    ctrl = SDWireController(
        sbc.sdwire.serial_number, sbc.sdwire.device_type, sbc=sbc, db=manager.db
    )
    flash_ok = False
    keepalive = None

    try:
        from labctl.sdwire import writer

        if writer.stopping:  # while this call waited for its turn
            return f"Error: {writer.stopping}. Nothing changed."

        # The relays the reboot will need are checked before the board is
        # switched off, not after the card has been written.
        if reboot and sbc.power_plug:
            from labctl.actuators.runtime import ActuationError, check_power_on

            try:
                check_power_on(manager, sbc)
            except ActuationError as e:
                return f"Error: {e}. Nothing changed."

        # Flashing can outlast the claim: keep the caller's claim alive
        # until the end, and power on only if it is still held.
        keepalive = _claim_keepalive(manager, sbc_name).start()

        # The card must not leave a running board (bus contention):
        # nothing is flashed if the board can't be switched off.
        from labctl.sdwire.power_guard import (
            power_off_before_host_switch,
            refuse_busy_card,
        )

        try:
            refuse_busy_card(ctrl)  # before the board is powered off
            power_off_before_host_switch(manager, sbc, no_plug_ok=no_plug_ok)
        except RuntimeError as e:
            return f"Error: {e}."

        # Switch SD to host and wait for device
        ctrl.switch_to_host()
        time_mod.sleep(2)

        block_dev = ctrl.get_block_device(settle_time=2)
        if not block_dev:
            block_dev = ctrl.get_block_device(settle_time=5)
        if not block_dev:
            return "Error: Block device not found after switching to host (waited 10s)"

        # Flash image (includes safety validation)
        # Read the checked, already-open file; the format follows the name
        # the caller gave (latest.img.xz -> build-4711 is still xz).
        result = ctrl.flash_image(
            image_path,
            image_fd=image_fd,
            timeout=timeout,
            stall_timeout=stall_timeout,
        )
        flash_ok = True

        parts = [
            f"Flashed {image_path} to {result['block_device']}",
            f"{result['bytes_written']} bytes in {result['elapsed_seconds']}s",
        ]

        # Post-flash partition copies
        if post_flash_copies:
            try:
                # Bounded without SIGKILL to sudo (#71); its exit status is
                # not checked (a failed re-read shows up in the copies).
                from labctl.sdwire import writer as card_writer

                card_writer.run_root_bounded(
                    ["sudo", "-n", "partprobe", block_dev],
                    timeout=30,
                    what=f"partprobe of {block_dev}",
                    busy_keys=(block_dev,),
                )
                time_mod.sleep(2)

                for spec in post_flash_copies:
                    if ":" not in spec:
                        parts.append(f"Skipped invalid copy: {spec}")

                if post_flash_pairs:
                    copied = ctrl.update_files(
                        1, post_flash_pairs, source_names=post_flash_names
                    )
                    for f in copied["copied"]:
                        parts.append(f"Post-flash copied: {f}")
            except RuntimeError as e:
                from labctl.sdwire.writer import CardWriteError

                if isinstance(e, CardWriteError):
                    # umount/sync cut short: the card may still be written
                    # or mounted on the host; don't switch it or power on.
                    raise
                parts.append(f"Post-flash copy error: {e}")

        # Switch back to DUT
        ctrl.switch_to_dut()

        # Reboot
        stop_reason = keepalive.checkpoint() if reboot and sbc.power_plug else None
        if stop_reason:
            parts.append(_left_off_text(sbc_name, stop_reason, "powered on"))
        elif reboot and sbc.power_plug:
            from labctl.actuators.runtime import (
                ActuationError,
                OutletWait,
                power_on_with_bindings,
            )
            from labctl.power import PowerController, PowerOutcomeUnknownError

            power_ctrl = PowerController.from_plug(sbc.power_plug)
            how = "not powered on"
            wait = OutletWait()
            try:
                ok = power_on_with_bindings(manager, sbc, power_ctrl, wait=wait)
                failure = None if ok else f"power_on failed on {sbc_name!r}"
            except PowerOutcomeUnknownError as e:
                failure, how = str(e), "not confirmed on"
            except (ActuationError, RuntimeError) as e:
                failure = str(e)
            if failure is None:
                note = wait.note()
                parts.append(f"Powered on {sbc_name}" + (f" ({note})" if note else ""))
            else:
                parts.insert(0, f"Error: {sbc_name} {how}: {failure}")

        result = ". ".join(parts)
        advisory = _claim_advisory(manager, sbc_name)
        return f"{result}\n\n{advisory}" if advisory else result

    except RuntimeError as e:
        if not getattr(e, "writer_stopped", True):
            # dd may still be writing (#71): never switch the card, and
            # keep the claim renewed until dd has exited.
            note, handed_over = _hold_while_writing(e, keepalive, sbc_name)
            if handed_over:
                keepalive = None
            return f"Error: {e}. {note}."
        from labctl.sdwire.writer import CardWriteError

        if not flash_ok or isinstance(e, CardWriteError):
            return f"Error: {e}. SD card left on host for inspection."
        try:
            ctrl.switch_to_dut()
        except Exception:
            pass
        return f"Error: {e}"
    finally:
        if keepalive is not None:
            keepalive.stop()
        os.close(image_fd)
        _close_fds(post_flash_pairs)


# ---------------------------------------------------------------------------
# Serial I/O Tools
# ---------------------------------------------------------------------------


@mcp.tool(annotations=TOOL_ANNOTATIONS["serial_capture"])
@_with_mcp_activity
def serial_capture(
    port_name: str,
    timeout: float = 15.0,
    until_pattern: str = "",
    tail: int | None = None,
) -> str:
    """Capture serial output from a port.

    Connects to the serial port via ser2net, captures output until timeout
    or pattern match, then disconnects. A claim you hold on the port's
    SBC is kept alive during a long capture.

    Args:
        port_name: Port alias or SBC name (SBC defaults to console port)
        timeout: Max seconds to capture (default: 15)
        until_pattern: Regex to stop on when matched (per line)
        tail: Return only last N lines (None = all); always includes the
            line that matched until_pattern
    """
    from labctl.serial.capture import (
        capture_serial_output,
        resolve_port,
    )

    manager = _get_manager()

    try:
        port = resolve_port(manager, port_name)
    except ValueError as e:
        return f"Error: {e}"

    # Capturing holds the board's ser2net session, so it is claim-checked
    # like serial_send.
    sbc = manager.get_sbc(port.sbc_id) if port.sbc_id else None
    if sbc:
        claim_err = _check_claim(manager, sbc.name, mutating=True)
        if claim_err:
            return claim_err

    if not port.tcp_port:
        return f"Error: Port '{port_name}' has no TCP port configured"

    # A long capture can outlast the claim: keep the caller's alive.
    keepalive = _claim_keepalive(manager, sbc.name) if sbc else nullcontext()
    try:
        with keepalive:
            result = capture_serial_output(
                tcp_host="localhost",
                tcp_port=port.tcp_port,
                timeout=timeout,
                until_pattern=until_pattern or None,
                tail=tail,
            )
        return result.to_mcp_string(pattern=until_pattern)
    except (RuntimeError, ValueError) as e:
        return f"Error: {e}"


# Captures to a file (#133, D029): this process's.
_CAPTURES = Captures()


def _capture_error(error: str, message: str) -> str:
    return json.dumps({"error": error, "message": message})


def _own(thing) -> bool:
    """The caller started this capture or boot test, or is an operator."""
    caller = _caller_actor()
    return caller.operator or not caller.keys().isdisjoint(thing.owner.keys())


def _open_capture_file(path: str, append: bool):
    """``(fd, resolved path, undo, None)`` for a new (or, with ``append``,
    any regular) file inside mcp.allowed_write_paths, or ``(None, None,
    None, error)``. ``undo()`` removes a file this call created."""
    from labctl.core.safe_open import open_regular_nonblocking

    folder, name = os.path.split(path)
    if not os.path.isabs(path) or name in ("", ".", ".."):
        return (
            None,
            None,
            None,
            _capture_error("bad_path", f"{path!r} is not an absolute file path"),
        )
    dir_fd, folder, err = _open_host_write_dir(folder)
    if err:
        return None, None, None, _capture_error("bad_path", err[len("Error: ") :])
    created = False
    try:
        flags = os.O_WRONLY | os.O_APPEND
        try:
            fd = open_regular_nonblocking(
                name, flags | os.O_CREAT | os.O_EXCL, 0o644, dir_fd=dir_fd
            )
            created = True
        except FileExistsError:
            if not append:
                return (
                    None,
                    None,
                    None,
                    _capture_error(
                        "file_exists",
                        f"{path!r} exists. Nothing was written; give another "
                        "path, or append=true to add to it.",
                    ),
                )
            fd = open_regular_nonblocking(name, flags, dir_fd=dir_fd)
            if os.fstat(fd).st_nlink > 1:
                os.close(fd)
                return (
                    None,
                    None,
                    None,
                    _capture_error("bad_path", f"{path!r} has other hard links"),
                )
    except OSError as e:
        return (
            None,
            None,
            None,
            _capture_error("bad_path", _host_open_error(path, e)[len("Error: ") :]),
        )
    finally:
        os.close(dir_fd)
    resolved = os.path.join(folder, name)
    made = os.fstat(fd)

    def undo() -> None:
        if created:
            try:
                if os.path.samestat(os.lstat(resolved), made):
                    os.unlink(resolved)
            except OSError:
                logger.debug("Not removing %s", resolved, exc_info=True)

    return fd, resolved, undo, None


def _end_released_captures(sbc_id: int) -> list[str]:
    """The caller has released this board: end the captures they run on it,
    so the next holder finds the console free. Returns their IDs."""
    keys = _caller_actor().keys()
    ended = []
    for capture in _CAPTURES.all():
        if (
            capture.running
            and capture.sbc_id == sbc_id
            and not keys.isdisjoint(capture.owner.keys())
        ):
            capture.stop("the board was released")
            ended.append(capture.id)
    return ended


def _capture_check(manager, port, keepalive):
    """What a running capture asks now and then: why it must end, or None.
    Its port may be removed or given to another board meanwhile, and its
    TCP number with it, and a capture mustn't record another board."""

    def check() -> str | None:
        try:
            now = manager.get_serial_port(port.sbc_id, port.port_type)
        except Exception:  # a busy database: ask again next time
            logger.debug("Reading serial port %s failed", port.id, exc_info=True)
            now = port
        if now is None or (now.tcp_port, now.device_path) != (
            port.tcp_port,
            port.device_path,
        ):
            return "the serial port was removed or reassigned"
        return keepalive.checkpoint() if keepalive is not None else None

    return check


@mcp.tool(annotations=TOOL_ANNOTATIONS["serial_capture_start"])
@_with_mcp_activity
def serial_capture_start(
    port_name: str,
    path: str,
    append: StrictBool = False,
    max_minutes: int | None = None,
) -> str:
    """Capture a serial console straight to a file, in the background.

    Returns at once with a capture_id; the capture runs on across power
    cycles, boot tests and your other calls until serial_capture_stop.
    Use it for output too long for a tool result, or to have everything
    around a power cycle. serial_capture, serial_send and boot_test on
    this server keep working on the port meanwhile. Other programs (the
    labctl CLI, another agent's server) can't open it until it ends.

    The file holds the raw bytes received, as they come. If the console
    connection drops (a USB adapter powered by the board), the capture
    connects again and lists the outage in ``gaps``.

    It also ends at max_minutes, when your claim on the board is lost or
    released, when the port is removed or reassigned, on a write error,
    when under 1 GiB of disk is free, and when this server exits. A claim
    you hold is kept alive while it runs.

    Args:
        port_name: Port alias or SBC name (SBC defaults to console port)
        path: Absolute path on the lab host of the file to write, inside
            mcp.allowed_write_paths. Missing directories are created. An
            existing file is refused unless append is true
        append: Add to the file if it exists (default false)
        max_minutes: End the capture after this long (default 120, or the
            maximum if lower; at most claims.max_duration_minutes, 1440
            unless configured)
    """
    from contextvars import copy_context

    from labctl.serial.capture import port_target, resolve_port
    from labctl.serial.file_capture import FileCapture

    longest = _get_config().claims.max_duration_minutes
    if max_minutes is None:
        max_minutes = min(120, longest)
    if not 1 <= max_minutes <= longest:
        return _capture_error(
            "max_minutes_out_of_bounds", f"max_minutes must be 1 to {longest}"
        )
    manager = _get_manager()
    try:
        port = resolve_port(manager, port_name)
    except ValueError as e:
        return _capture_error("unknown_port", str(e))
    sbc = manager.get_sbc(port.sbc_id) if port.sbc_id else None
    if sbc:
        claim_err = _check_claim(manager, sbc.name, mutating=True)
        if claim_err:
            return claim_err
    if not port.tcp_port:
        return _capture_error(
            "no_tcp_port", f"Port '{port_name}' has no TCP port configured"
        )
    running = _CAPTURES.running_on("localhost", port.tcp_port)
    if running is not None:
        running.recheck()  # the claim it began with may just have been lost
    if running is not None and running.running:
        by = f"to {running.path} ({running.id})" if _own(running) else "by someone else"
        return _capture_error(
            "already_capturing", f"Port '{port_name}' is already being captured {by}"
        )

    fd, resolved, undo, err = _open_capture_file(path, append)
    if err:
        return err

    target = port_target(manager, port)
    context = copy_context()  # the caller, for the event at the end
    keepalive = (
        _claim_keepalive(manager, sbc.name, adopt=True, sbc_id=sbc.id) if sbc else None
    )

    def record_end() -> None:
        target.record(
            "serial_capture_end",
            capture_id=capture.id,
            path=resolved,
            bytes=capture.bytes_written,
            reason=capture.end_reason,
        )

    def on_end() -> None:
        if keepalive is not None:
            keepalive.stop()
        context.run(record_end)

    capture = FileCapture(
        port_name=port_name,
        sbc_name=sbc.name if sbc else None,
        sbc_id=sbc.id if sbc else None,
        path=resolved,
        fd=fd,
        host="localhost",
        tcp_port=port.tcp_port,
        max_seconds=max_minutes * 60,
        owner=_caller_actor(),
        check=_capture_check(manager, port, keepalive),
        on_end=on_end,
    )
    if keepalive is not None:
        keepalive.start()
    try:
        capture.start()
    except (RuntimeError, OSError) as e:
        if keepalive is not None:
            keepalive.stop()
        undo()
        return _capture_error("not_started", str(e))
    _CAPTURES.add(capture)
    target.record("serial_capture_start", capture_id=capture.id, path=resolved)
    return json.dumps(capture.to_dict())


def _find_capture(capture_id: str):
    """``(capture, None)`` or ``(None, error)``."""
    capture = _CAPTURES.get(capture_id)
    if capture is None:
        return None, _capture_error(
            "unknown_capture",
            f"No capture {capture_id!r} on this server. A restart ends "
            "captures; what they wrote is still in their files.",
        )
    if not _own(capture):
        return None, _capture_error(
            "not_your_capture", f"Capture {capture_id} was started by someone else"
        )
    return capture, None


@mcp.tool(annotations=TOOL_ANNOTATIONS["serial_capture_stop"])
@_with_mcp_read_activity
def serial_capture_stop(capture_id: str) -> str:
    """End a capture started with serial_capture_start.

    Returns once the file is complete: its path, the bytes written, when
    the capture started and ended (server clock, UTC), why it ended and
    any gaps. A capture that has already ended is reported the same way.

    Args:
        capture_id: As serial_capture_start returned it
    """
    capture, err = _find_capture(capture_id)
    if err:
        return err
    capture.stop()
    return json.dumps(capture.to_dict())


@mcp.tool(annotations=TOOL_ANNOTATIONS["serial_capture_status"])
@_with_mcp_read_activity
def serial_capture_status(capture_id: str = "") -> str:
    """The state of a capture to a file, or of all of yours.

    Gives status (running or ended), connected, path, bytes so far,
    started_at, ended_at, end_reason and gaps. Read the file itself for
    the output. Captures are forgotten when this server restarts.

    Args:
        capture_id: One capture; leave it out to list yours
    """
    if capture_id:
        capture, err = _find_capture(capture_id)
        return err or json.dumps(capture.to_dict())
    return json.dumps({"captures": [c.to_dict() for c in _CAPTURES.all() if _own(c)]})


def _serial_send_payload(
    data: str, newline: bool | None, keys: list[str] | None, data_hex: str | None
) -> list[bytes]:
    """The parts serial_send writes (one per named key, with a short pause
    between them); ValueError for bad keys or hex."""
    from labctl.serial.keys import decode_hex, encode_keys

    if data_hex is not None:
        if data or keys:
            raise ValueError("data_hex can't be combined with data or keys")
        parts = [decode_hex(data_hex)]
    else:
        parts = ([data.encode("utf-8")] if data else []) + encode_keys(keys or [])
    text_only = data_hex is None and keys is None
    if newline is None:
        newline = text_only
    parts = [p for p in parts if p]
    if newline:
        if parts and text_only:
            parts[-1] += b"\r\n"  # text and its line end in one write
        else:
            parts.append(b"\r\n")
    return parts


def _serial_send_preview(arguments: dict) -> dict:
    """The exact bytes a serial_send call will write, for its confirmation."""
    raw = b"".join(
        _serial_send_payload(
            arguments.get("data", ""),
            arguments.get("newline"),
            arguments.get("keys"),
            arguments.get("data_hex"),
        )
    )
    return {"bytes_hex": raw.hex(" "), "byte_count": len(raw)}


_CONFIRM_PREVIEWS["serial_send"] = _serial_send_preview


def _no_plug_refusal_mcp(sbc, no_plug_ok: bool) -> str | None:
    """The refusal for writing the card of a board with no power plug
    (power_guard.power_off_before_host_switch fails closed), unless the
    caller passed no_plug_ok=true."""
    if sbc.power_plug or no_plug_ok:
        return None
    from labctl.sdwire.power_guard import no_plug_refusal

    return (
        f"Error: {no_plug_refusal(sbc)}. Once you've made sure it is off, "
        "call again with no_plug_ok=true."
    )


def _sdwire_write_preview(arguments: dict) -> dict | None:
    """The plan of a call that writes a board's SD card (sdwire_update,
    flash_image): whether the board is switched off first, and for a
    rebooting sdwire_update the cycle delay. A board with no plug refuses
    the call here unless no_plug_ok (ValueError: no token)."""
    manager = _get_manager()
    claim_err = _check_claim(manager, arguments.get("sbc_name"), mutating=True)
    if claim_err:
        raise _PreviewRefusal(claim_err)
    sbc = manager.get_sbc_by_name(arguments.get("sbc_name"))
    if sbc is None or not sbc.sdwire:
        return None  # the tool reports it
    no_plug_err = _no_plug_refusal_mcp(sbc, bool(arguments.get("no_plug_ok")))
    if no_plug_err:
        raise ValueError(no_plug_err[len("Error: ") :])
    plan = {
        "power_off": (
            f"switch {sbc.name} off before taking its card"
            if sbc.power_plug
            else "not switched off: no power plug (no_plug_ok)"
        )
    }
    delay = _cycle_delay_preview(arguments) if "partition" in arguments else None
    plan.update(delay or {})
    return plan


def _cycle_delay_preview(arguments: dict) -> dict | None:
    """The delay a power-cycling call will wait, for its confirmation.

    The largest of the floors of the boards on its outlet (each its stored
    delay, or 3 s) is the minimum (board_cycle_delay); an
    out-of-range stored or requested delay refuses the call (ValueError).
    None when the call doesn't power-cycle or the board isn't found (the
    tool reports that)."""
    if arguments.get("reboot") is False:
        return None
    manager = _get_manager()
    # The claim comes first, as in the tool: a claimed board is refused
    # with the claim error, not a plan (or a delay error).
    claim_err = _check_claim(manager, arguments.get("sbc_name"), mutating=True)
    if claim_err:
        raise _PreviewRefusal(claim_err)
    sbc = manager.get_sbc_by_name(arguments.get("sbc_name"))
    if sbc is None or not sbc.power_plug:
        return None
    from labctl.actuators.runtime import board_cycle_delay

    delay = board_cycle_delay(manager, sbc, arguments.get("delay"))
    return {"cycle_delay_seconds": delay.seconds, "cycle_delay_source": delay.source}


for _tool in (
    "power_cycle",
    "enter_recovery",
    "exit_recovery",
    "boot_test",
):
    _CONFIRM_PREVIEWS[_tool] = _cycle_delay_preview
_CONFIRM_PREVIEWS["sdwire_update"] = _sdwire_write_preview
_CONFIRM_PREVIEWS["flash_image"] = _sdwire_write_preview


@mcp.tool(annotations=TOOL_ANNOTATIONS["serial_send"])
@_with_mcp_activity
def serial_send(
    port_name: str,
    data: str = "",
    newline: Optional[StrictBool] = None,
    capture_timeout: float | None = None,
    capture_until: str = "",
    keys: list[str] | None = None,
    data_hex: _TextOrOmittedArg = None,
) -> str:
    """Send data to a serial port, optionally capturing the response.

    Connects to the serial port via ser2net, sends data, optionally
    captures the response, then disconnects.

    Control characters can't be typed into ``data`` (they are lost before
    they reach the server): name keys in ``keys`` instead, e.g. ["F11"]
    for the UEFI boot menu, ["Down", "Down", "Enter"], ["Ctrl-C"] to stop
    U-Boot autoboot, or give raw bytes as ``data_hex``.

    Args:
        port_name: Port alias or SBC name (SBC defaults to console port)
        data: Text to send
        newline: Append \\r\\n at the end (default: True for data alone,
            False when keys or data_hex is given)
        capture_timeout: If set, capture response for this many seconds
        capture_until: If set, capture until this regex matches a line
        keys: Named keys sent after data, in order, with a short pause
            between keys (case-insensitive): ESC, Enter, Tab, Space,
            Backspace (0x08), Up, Down, Left, Right, Home, End, Insert,
            Delete, PgUp, PgDn, F1-F12, Ctrl-A..Ctrl-Z (or Ctrl+C, ^C).
            xterm encodings (F11 = ESC [ 2 3 ~), not yet checked against
            real firmware. Function keys differ by terminal type: if one
            is ignored, find the firmware's terminal type and send its
            sequence as data_hex (e.g. EDK2 VT100+ F11 = ESC !, "1b21").
            Backspace is 0x08 (U-Boot, EDK2); Linux ttys usually erase
            with 0x7F (data_hex "7f").
        data_hex: Raw bytes as hex, e.g. "1b5b32337e" (spaces allowed);
            not combined with data or keys
    """
    from labctl.serial.capture import (
        port_target,
        resolve_port,
        send_serial_data,
    )

    try:
        payload = _serial_send_payload(data, newline, keys, data_hex)
    except ValueError as e:
        return f"Error: {e}"

    manager = _get_manager()

    try:
        port = resolve_port(manager, port_name)
    except ValueError as e:
        return f"Error: {e}"

    # Resolve port → SBC for claim enforcement
    sbc = manager.get_sbc(port.sbc_id) if port.sbc_id else None
    if sbc:
        claim_err = _check_claim(manager, sbc.name, mutating=True)
        if claim_err:
            return claim_err

    if not port.tcp_port:
        return f"Error: Port '{port_name}' has no TCP port configured"

    try:
        result = send_serial_data(
            tcp_host="localhost",
            tcp_port=port.tcp_port,
            data=payload,
            newline=False,
            capture_timeout=capture_timeout,
            capture_until=capture_until or None,
            target=port_target(manager, port),
        )
        result_str = result.to_mcp_string(pattern=capture_until)
        if sbc:
            advisory = _claim_advisory(manager, sbc.name)
            return f"{result_str}\n\n{advisory}" if advisory else result_str
        return result_str
    except RuntimeError as e:
        return f"Error: {e}"


# ---------------------------------------------------------------------------
# Boot Test
# ---------------------------------------------------------------------------


@mcp.tool(annotations=TOOL_ANNOTATIONS["boot_test"])
@_with_mcp_self_locked_activity
def boot_test(
    sbc_name: str,
    expect_pattern: str,
    runs: int = 10,
    timeout: float = 30.0,
    image: str = "",
    dest: str = "",
    partition: int = 1,
    output_dir: str = "",
    stop_on_failure: StrictBool = False,
    background: StrictBool = False,
) -> str:
    """Automated boot reliability testing.

    With many runs, use background=true: the call returns a test_id at
    once, and boot_test_status gives each run's result as it ends.

    Optionally deploys an image (the SBC is powered off first; nothing is
    deployed if it can't be), then reboots the SBC multiple times
    (waiting the largest stored cycle delay among the boards on its plug
    outlet, each counting as 3 s if it has none, between off and on),
    capturing serial output each time. Reports how many boots
    successfully reached the expected pattern.

    A claim you hold on the SBC is kept alive while the test runs. Before
    each run's power cycle the test stops if someone else has claimed the
    SBC or a board sharing its hardware, or your claim was lost meanwhile
    (released, force-released or expired): the result then starts with
    "Stopped: <reason>" and its result line says INCOMPLETE (or STOPPED
    before the first run). Still claim it for the whole test (see
    renew_sbc_claim).

    While the test runs, other calls on the SBC, or on a board sharing its
    hardware (outlet, SDWire, console, relay channel), are refused with board_busy
    (serial_capture_start is not), and release_sbc of it is refused. Other
    boards' calls go on between its power cycles.

    Args:
        sbc_name: Name of the SBC to test
        expect_pattern: Regex that indicates successful boot
        runs: Number of boot cycles (default: 10)
        timeout: Seconds to wait per boot (default: 30)
        image: File to deploy (omit to skip the deploy): an uploaded image's bare
            name (see list_images), or an absolute host path inside
            mcp.allowed_read_paths
        dest: Destination filename on SD card (required with image)
        partition: Partition number for deploy (default: 1)
        output_dir: Save per-run output to files here (run_01.txt, ...; a
            run with no console output gets a note saying so), and add a
            line per run to results.jsonl; must be inside
            mcp.allowed_write_paths
        stop_on_failure: Stop at the first failed run (default false: make
            all runs). No further run starts and the board's power isn't
            touched again, so an OS it fell back to isn't cut off mid-write.
            The result then says how many runs were attempted and how the
            board was left, quotes the end of the failed run's console
            output, and has "stopped_early: true" (and INCOMPLETE in its
            result line) if runs were left, "stopped_early: false" if not.
            With runs=1 it can't stop you: check for FAIL before you call
            again
        background: Return at once with JSON: the test_id and the test's
            state (default false: return when all runs are done). The test
            ends with this server: over stdio, with your session
    """
    if runs < 1:
        return "Error: runs must be at least 1"
    if timeout <= 0:
        return "Error: timeout must be positive"

    with _hardware():
        execute, answer, abandon = _prepare_boot_test(
            sbc_name=sbc_name,
            expect_pattern=expect_pattern,
            runs=runs,
            timeout=timeout,
            image=image,
            dest=dest,
            partition=partition,
            output_dir=output_dir,
            stop_on_failure=stop_on_failure,
            background=background,
        )
    if execute is None:
        return answer
    if not background:
        return execute()

    from contextvars import copy_context

    context = copy_context()  # the caller, for the claim and the activity log
    context.run(_PROGRESS_NOTE.set, None)
    thread = threading.Thread(
        target=context.run, args=(execute,), daemon=True, name=f"boot-test-{sbc_name}"
    )
    try:
        thread.start()
    except RuntimeError as e:  # no more threads
        abandon(str(e))
        return f"Error: {e}. Nothing changed."
    return answer


def _prepare_boot_test(**arguments):
    """Check a boot_test call and reserve its boards, under the hardware
    lock. Returns ``(execute, answer, abandon)``: ``execute()`` makes the
    runs and returns the result text, ``answer`` is what a background call
    returns, and ``abandon(error)`` gives up instead; or ``(None, refusal,
    None)``."""
    checked = _checked_boot_test(**arguments)
    return (None, checked, None) if isinstance(checked, str) else checked


def _checked_boot_test(
    *,
    sbc_name: str,
    expect_pattern: str,
    runs: int,
    timeout: float,
    image: str,
    dest: str,
    partition: int,
    output_dir: str,
    stop_on_failure: bool,
    background: bool,
):
    """:func:`_prepare_boot_test`, but a refusal is just its text."""
    import re

    from labctl.core.audit import Target
    from labctl.serial.boot_test import OffTime, run_boot_test
    from labctl.serial.boot_tests import BootTest

    try:
        re.compile(expect_pattern)
    except re.error as e:
        return f"Error: expect_pattern isn't a valid regex: {e}. Nothing changed."

    manager = _get_manager()
    claim_err = _check_claim(manager, sbc_name, mutating=True)
    if claim_err:
        return claim_err
    sbc = manager.get_sbc_by_name(sbc_name)
    if not sbc:
        return f"Error: SBC '{sbc_name}' not found"
    if not sbc.console_port or not sbc.console_port.tcp_port:
        return f"Error: SBC '{sbc_name}' has no console port with TCP configured"
    if not sbc.power_plug:
        return f"Error: SBC '{sbc_name}' has no power plug assigned"

    if image and not dest:
        return "Error: dest is required when image is specified"

    # Every run power-cycles through the pre_power relays and waits the
    # board's cycle delay: check both before deploying anything.
    from labctl.actuators.runtime import (
        ActuationError,
        board_cycle_delay,
        check_power_on,
    )

    try:
        cycle_delay = board_cycle_delay(manager, sbc)
        check_power_on(manager, sbc)
    except (ActuationError, ValueError) as e:
        return f"Error: {e}. Nothing changed."

    # Host paths: the image is read, per-run output is written (D012).
    # Both are checked and opened now; I/O then goes through these
    # descriptors, never the paths. `dest` is a path on the SD card.
    image_fd = output_dir_fd = None
    if image:
        image_fd, path_err = _open_host_read(image)
        if path_err:
            return path_err
    if output_dir:
        output_dir_fd, output_dir, path_err = _open_host_write_dir(output_dir)
        if path_err:
            if image_fd is not None:
                os.close(image_fd)
            return path_err

    # Build deploy function
    deploy_fn = None
    if image and dest:

        def _deploy():
            from labctl.sdwire import SDWireController

            if not sbc.sdwire:
                raise RuntimeError(f"No SDWire assigned to '{sbc_name}'")
            from labctl.sdwire.power_guard import deploy_to_card

            ctrl = SDWireController(
                sbc.sdwire.serial_number, sbc.sdwire.device_type, sbc=sbc, db=manager.db
            )
            # The card must not leave a running board (bus contention):
            # the board is switched off first, and nothing is deployed if
            # that fails. The first run powers it back on.
            deploy_to_card(
                manager,
                sbc,
                ctrl,
                lambda: ctrl.update_files(
                    partition,
                    [(image_fd, dest)],
                    source_names=[os.path.basename(image)],
                ),
            )

        deploy_fn = _deploy

    # Build power cycle function
    off_time = OffTime()
    from labctl.actuators.runtime import ActuationError, power_cycle_with_bindings

    def power_cycle_fn():
        from labctl.power import PowerController

        power_ctrl = PowerController.from_plug(sbc.power_plug)
        off_time.controller = power_ctrl
        try:
            ok = power_cycle_with_bindings(
                manager, sbc, power_ctrl, cycle_delay, sleep_fn=off_time
            )
        except ActuationError as e:
            # Recorded as a failed run, like a plug failure.
            raise RuntimeError(str(e)) from e
        if not ok:
            raise RuntimeError(f"power_on failed on {sbc_name!r}")

    def close_files() -> None:
        for fd in (image_fd, output_dir_fd):
            if fd is not None:
                os.close(fd)

    # Every kind of shared hardware, as claims cover: a send to a shared
    # console, or a shared relay switched, would spoil a boot too.
    names = set().union(*manager.hardware_sharers(sbc_name).values())
    sharers = [manager.get_sbc_by_name(n) for n in names]
    output_key = None
    if output_dir_fd is not None:
        st = os.fstat(output_dir_fd)
        output_key = (st.st_dev, st.st_ino)
    test = BootTest(
        sbc_name=sbc_name,
        sbc_id=sbc.id,
        boards=[b.id for b in sharers if b is not None],
        runs=runs,
        owner=_caller_actor(),
        output_dir=output_dir or None,
        output_key=output_key,
        background=background,
    )
    try:
        _BOOT_TESTS.add(test)
    except BoardBusyError as e:  # it has a board sharing this one's hardware
        close_files()
        return _board_busy(e.test, sbc_name)
    except OutputDirBusyError as e:
        close_files()
        return f"Error: {e}: its files would be overwritten. Nothing changed."

    # The run can outlast the claim: keep the caller's claim alive, and
    # stop between runs once it is lost or someone else claims the board.
    # A background caller may also claim it only once the test runs.
    keepalive = _claim_keepalive(manager, sbc_name, adopt=background, sbc_id=sbc.id)

    def abandon(error: str) -> None:
        try:
            keepalive.stop()
            close_files()
        finally:  # or its boards stay busy until the server restarts
            test.end(summary="", error=error)

    try:
        keepalive.start()
    except BaseException as e:
        abandon(str(e))
        raise

    def deploy() -> None:
        deploy_fn()
        test.deployed()

    def cycle() -> None:
        power_cycle_fn()  # if it fails, record_run says what is owed
        test.cycle_over()

    def progress(number: int, total: int, run) -> None:
        test.record_run(run)
        _note_boot_run(number, total, run)

    def run_all():
        return run_boot_test(
            sbc_name=sbc_name,
            expect_pattern=expect_pattern,
            tcp_host="localhost",
            tcp_port=sbc.console_port.tcp_port,
            power_cycle_fn=cycle,
            runs=runs,
            timeout=timeout,
            deploy_fn=deploy if deploy_fn else None,
            image=image or None,
            dest=dest or None,
            partition=partition,
            output_dir=output_dir or None,
            output_dir_fd=output_dir_fd,
            progress_fn=progress,
            before_run_fn=lambda: test.may_not_go_on(keepalive.checkpoint),
            claim_check_fn=keepalive.checkpoint,
            stop_on_failure=stop_on_failure,
            off_time=off_time,
            hardware=lambda: _hardware(
                lambda: test.due_stop() or keepalive.checkpoint()
            ),
            test_id=test.id,
            target=Target(manager.db, sbc),
        )

    def execute() -> str:
        handed_over = False
        result = None
        text = error = ""
        try:
            result = run_all()
            text = result.format_summary()
            if result.stopped_reason:
                text = f"Stopped: {result.stopped_reason}\n\n{text}"
        except RuntimeError as e:
            error = str(e)
            text = f"Error: {e}"
            if not getattr(e, "writer_stopped", True):
                # The deploy's flush may still be writing the card (#71).
                note, handed_over = _hold_while_writing(e, keepalive, sbc_name)
                text = f"Error: {e}. {note}."
        except BaseException as e:
            error = str(e) or type(e).__name__
            text = f"Error: {error}"
            if not background:
                raise
            logger.exception("Boot test %s failed", test.id)
        finally:
            try:
                if not handed_over:
                    keepalive.stop()
                close_files()
                if result is not None:
                    advisory = _claim_advisory(manager, sbc_name)
                    text = f"{text}\n\n{advisory}" if advisory else text
            finally:
                test.end(result, summary=text, error=error)
        return text

    return execute, json.dumps(test.to_dict()), abandon


def _find_boot_test(test_id: str):
    """``(test, None)`` or ``(None, error)``."""
    test = _BOOT_TESTS.get(test_id)
    if test is None:
        message = (
            f"No boot test {test_id!r} on this server. A restart ends tests; "
            "results.jsonl in the test's output_dir has the runs it made."
        )
        return None, json.dumps({"error": "unknown_boot_test", "message": message})
    if not _own(test):
        message = f"Boot test {test_id} was started by someone else"
        return None, json.dumps({"error": "not_your_boot_test", "message": message})
    return test, None


@mcp.tool(annotations=TOOL_ANNOTATIONS["boot_test_status"])
@_with_mcp_read_activity
def boot_test_status(
    test_id: str = "", after_run: int = 0, wait_seconds: float = 0
) -> str:
    """How a boot test is doing, run by run, or all of your tests.

    status is running, finished (every run made, or stop_on_failure ended
    it: see stopped_early), stopped (before all its runs: stopped_reason)
    or failed (error, e.g. the deploy). runs has each run made: passed,
    elapsed_seconds (to the pattern), started_at, ended_at, last_line and
    error. Once the test is over, summary is the text boot_test returns.

    To follow a test, call this with after_run set to runs_attempted from
    the call before and wait_seconds=60, until status isn't running.

    Args:
        test_id: As boot_test(background=true) returned it; leave it out to
            list your tests, also those of a boot_test call that is still
            waiting or was cut off
        after_run: Give only the runs after this one
        wait_seconds: Wait up to this long (0 to 60) for a run after
            after_run to end, or the test
    """
    if not 0 <= wait_seconds <= 60:
        return json.dumps(
            {"error": "bad_wait_seconds", "message": "wait_seconds must be 0 to 60"}
        )
    if not test_id:
        tests = [t.to_dict(after_run) for t in _BOOT_TESTS.all() if _own(t)]
        return json.dumps({"tests": tests})
    test, err = _find_boot_test(test_id)
    if err:
        return err
    if wait_seconds:
        test.wait(after_run, wait_seconds)
    return json.dumps(test.to_dict(after_run))


@mcp.tool(annotations=TOOL_ANNOTATIONS["boot_test_stop"])
@_with_mcp_read_activity
def boot_test_stop(test_id: str) -> str:
    """End a boot test before its next power cycle.

    Returns at once. The run in progress goes on to its end (up to the
    test's timeout), and a power cycle is never cut off between off and
    on; then the test's status is stopped. The board is left as that run
    left it. During the deploy, which has the board switched off, the
    first run is still made: it switches the board on again. After a
    power cycle that failed, up to two more runs are made for the same
    reason; if they fail too, the summary says the board may be off.

    Args:
        test_id: As boot_test(background=true) returned it, or from
            boot_test_status
    """
    test, err = _find_boot_test(test_id)
    if err:
        return err
    if test.running:
        test.request_stop("boot_test_stop was called")
    return json.dumps(test.to_dict())


_SERVER_EXITING = "the MCP server is shutting down"

# How long a stopping HTTP server waits for the calls still running. The
# unit's TimeoutStopSec is longer, for a board that is switched off.
_EXIT_GRACE_SECONDS = 80


def _exit_after_grace() -> None:
    """End the process if the calls still running outlast the grace, but
    not while a boot test has its board switched off."""
    _time_mod.sleep(_EXIT_GRACE_SECONDS)
    _BOOT_TESTS.wait_safe()
    logger.warning("Exiting with calls still running")
    os._exit(1)


def _stop_boot_tests() -> None:
    """The server is about to exit, or its stdio client has gone: start no
    further run. Safe in a signal handler."""
    _BOOT_TESTS.stopping = _SERVER_EXITING


def _end_boot_tests() -> None:
    """_stop_boot_tests, and let a power cycle or deploy in progress
    finish and switch its board on, so that no board is left off."""
    _stop_boot_tests()
    _BOOT_TESTS.wait_safe()


def _on_exit_signal(signum, frame) -> None:
    """A signal that ends the server: as without a handler, but not while
    a boot test has its board switched off. A second one isn't delayed."""
    import signal

    _stop_boot_tests()
    signal.signal(signum, signal.SIG_DFL)

    def leave() -> None:
        _BOOT_TESTS.wait_safe()
        os.kill(os.getpid(), signum)

    if _BOOT_TESTS.unsafe():
        threading.Thread(target=leave, daemon=True, name="exit-signal").start()
    else:
        os.kill(os.getpid(), signum)


@contextmanager
def _exit_signals(transport: str):
    """Handle the signals that would end the server at once: SIGHUP (the
    terminal or SSH session closed), unless it is ignored (nohup), and
    SIGTERM over stdio. uvicorn handles SIGTERM itself (_http_server), and
    SIGINT cancels the stdio loop (_StreamWithEnd)."""
    import signal

    old = {}
    if threading.current_thread() is threading.main_thread():
        signals = [signal.SIGHUP]
        if transport == "stdio":
            signals.append(signal.SIGTERM)
        for sig in signals:
            if signal.getsignal(sig) != signal.SIG_IGN:
                old[sig] = signal.signal(sig, _on_exit_signal)
    try:
        yield
    finally:
        for sig, handler in old.items():
            signal.signal(sig, handler)


# ---------------------------------------------------------------------------
# Uploaded images (D014)
# ---------------------------------------------------------------------------
#
# A tool's arguments are text the model writes out, so a disk image can't
# travel in one. Clients upload with their own shell to the MCP HTTP server
# (PUT /images/<name>, the same API key) into mcp.upload_dir; tools then
# take the bare name. labctl.core.images has the rules.


def _image_store():
    """The store for mcp.upload_dir, or None when uploads are off."""
    from labctl.core.images import ImageStore

    upload_dir = _get_config().mcp.upload_dir
    if not upload_dir:
        return None
    return ImageStore(upload_dir, _get_manager().db)


def _image_caller():
    from labctl.core.images import Caller

    return Caller(user=_authenticated_user(), operator=_caller_is_operator())


_UPLOADS_OFF = "Error: image uploads are off on this server (mcp.upload_dir is not set)"


def _stdio_host_path_route() -> str:
    """How a stdio session uses an image that is already on the lab host."""
    read_paths = ", ".join(_get_config().mcp.allowed_read_paths) or "(none set)"
    return (
        "Pass the image's absolute host path to flash_image, sdwire_update "
        "or boot_test; it must be inside mcp.allowed_read_paths "
        f"({read_paths}). To use a build directory in place, ask the user "
        "to add it to mcp.allowed_read_paths in config.yaml and restart "
        "this MCP server (the config is read when it starts)."
    )


def _stdio_image_routes() -> list[str]:
    """How a stdio session, which has no upload route, gets an image in.

    stdio servers usually run on the lab host as the user who started
    them, so the client's shell can use host files directly. The copy and
    HTTP routes end in a bare name, so they are offered only when bare
    names resolve here (upload_dir set and inside allowed_read_paths).
    """
    routes = [_stdio_host_path_route()]
    upload_dir = _get_config().mcp.upload_dir
    if _resolve_host_path(upload_dir, "read")[1]:
        return routes
    if os.access(upload_dir, os.W_OK | os.X_OK):
        access = "this session can create files there"
    else:
        access = "this session can't write there"
    routes.append(
        f"Copy the image with your shell into {upload_dir} ({access}) and "
        "pass its bare name. Copy to a unique temp name in the same "
        "directory and rename it into place, so no session reads a "
        "half-written image, and remove the temp file if the copy fails "
        "(set name to the image name): "
        "name=sdcard.img; "
        f"t=$(mktemp {shlex.quote(upload_dir + '/.upload-XXXXXX')}) && "
        f'{{ cp build/sdcard.img "$t" && chmod 644 "$t" && mv "$t" '
        f'{shlex.quote(upload_dir)}/"$name"; }} || rm -f "$t". '
        "Check free space first (df); this copy isn't counted by the "
        "upload free-space checks. Pick a "
        "name not in list_images, since one copied over replaces that image "
        "for everyone. Names are 1-128 letters, digits, '.', '_', '+' or "
        "'-', starting with a letter or digit. Images put there this way "
        "have no recorded uploader, so only operators may replace or delete "
        "them through labctl."
    )
    routes.append(
        "If the lab host also runs the HTTP MCP service (labctl mcp --http) "
        f"with the same upload_dir ({upload_dir}), you can PUT the image to "
        "its /images/<name> route instead; this session can't tell its URL "
        "or whether it needs an API key, so ask the user for both."
    )
    return routes


def _upload_instructions() -> dict:
    if _SESSION_KIND != "mcp-http":
        return {
            "available": False,
            "message": "This stdio session has no upload route (that is on "
            "the HTTP transport). These alternatives assume your shell is on "
            "the lab host, as it is when the client starts labctl mcp locally "
            "(not over ssh).",
            "alternatives": _stdio_image_routes(),
        }
    auth = (
        ' -H "Authorization: Bearer $LABCTL_API_KEY"'
        if mcp._token_verifier is not None
        else ""
    )
    scheme = "https" if _http_tls else "http"
    return {
        "available": True,
        "method": "PUT",
        "url": "<your MCP URL without /mcp>/images/<name>",
        "example": (
            "curl --fail-with-body -T build/sdcard.img" + auth + " "
            f'"{scheme}://lab.example.com:8080/images/sdcard.img'
            '?sha256=$(sha256sum build/sdcard.img | cut -d" " -f1)"'
        ),
        "notes": [
            "Use the scheme, host and port of the MCP URL your client is "
            "configured with, and the same API key.",
            "sha256 is optional; when given, a mismatch stores nothing.",
            "Add overwrite=1 to replace an image you uploaded (operators: "
            "any image).",
            "Then pass the bare name to flash_image, sdwire_update copies "
            "or boot_test.",
        ],
    }


@mcp.tool(annotations=TOOL_ANNOTATIONS["list_images"])
@_with_mcp_activity
def list_images() -> str:
    """List the images uploaded to this server (mcp.upload_dir), and how to
    upload one.

    Files can't be sent in tool arguments: upload them with your shell to
    this MCP server over HTTP (the response's ``upload`` section has the
    URL and a curl example), then pass the bare name (e.g.
    "sdcard.img") as flash_image's image_path, an sdwire_update copy
    source ("zImage:zImage") or boot_test's image. stdio sessions have no
    upload route; they run on the lab host and can pass an absolute host
    path inside mcp.allowed_read_paths instead (the ``upload`` section
    lists the alternatives).
    """
    from labctl.core.images import ImageError

    store = _image_store()
    if store is None:
        if _SESSION_KIND != "mcp-http":
            return _UPLOADS_OFF + ". " + _stdio_host_path_route()
        return _UPLOADS_OFF
    try:
        images = store.list()
    except ImageError as e:
        if _SESSION_KIND != "mcp-http":
            return f"Error: {e.message}. {_stdio_host_path_route()}"
        return f"Error: {e.message}"
    max_mb = _get_config().mcp.max_upload_mb
    return json.dumps(
        {
            "upload_dir": store.directory,
            "max_upload_mb": max_mb,
            "images": images,
            "upload": _upload_instructions(),
        },
        indent=2,
    )


@mcp.tool(annotations=TOOL_ANNOTATIONS["delete_image"])
@_with_mcp_activity
def delete_image(name: str) -> str:
    """Delete an uploaded image from mcp.upload_dir.

    Only the user who uploaded it, or an operator, may delete it. A tool
    already reading the image (a flash in progress) keeps reading it.

    Args:
        name: The image's bare name, as list_images shows it
    """
    from labctl.core import audit
    from labctl.core.images import ImageError

    store = _image_store()
    if store is None:
        return _UPLOADS_OFF
    try:
        store.delete(name, _image_caller())
    except ImageError as e:
        audit.emit(
            store.db,
            action="image_delete",
            entity_type="image",
            entity_name=name,
            result="forbidden" if e.status == 403 else "error",
            details={"error": e.code},
        )
        return f"Error: {e.message}"
    except Exception as e:  # noqa: BLE001 - an error result and an audit row
        logger.exception("Deleting image %r failed", name)
        audit.emit(
            store.db,
            action="image_delete",
            entity_type="image",
            entity_name=name,
            result="error",
            details={"error": type(e).__name__},
        )
        return f"Error: could not delete image '{name}': {e}"
    audit.emit(store.db, action="image_delete", entity_type="image", entity_name=name)
    return f"Deleted image: {name}"


# Host/Origin checks for the upload route: the SDK applies
# transport_security to /mcp only. run_server sets this to what /mcp gets;
# _UNSET (a server built another way) checks as for a loopback bind.
_UNSET = object()
_http_security = _UNSET
# Whether the HTTP transport serves TLS (for the upload instructions).
_http_tls = False


def _upload_security():
    if _http_security is _UNSET:
        from labctl.core.config import McpConfig

        return _transport_security("127.0.0.1", McpConfig())
    return _http_security


_TRUE_WORDS = ("1", "true", "yes", "on")
# Body bytes buffered before each write to disk (one thread hop per write).
_UPLOAD_WRITE_BYTES = 4 << 20


@mcp.custom_route("/images/{name}", methods=["PUT"])
async def upload_image_route(request):
    """PUT /images/<name>: store the body as an image in mcp.upload_dir.

    The SDK serves custom routes without its auth check, so this checks
    Host/Origin and the API key itself, as /mcp does. Query: overwrite=1
    to replace an existing image (its uploader or an operator), sha256=HEX
    to verify the data before it's stored. Content-Length is required.
    """
    from mcp.server.transport_security import TransportSecurityMiddleware
    from starlette.requests import ClientDisconnect
    from starlette.responses import JSONResponse

    from labctl.core import audit
    from labctl.core.images import ImageError

    def refuse(code: str, status: int, message: str, **headers) -> JSONResponse:
        return JSONResponse(
            {"error": code, "message": message}, status_code=status, headers=headers
        )

    security = _upload_security()
    if security is not None:
        refused = await TransportSecurityMiddleware(security).validate_request(
            request, is_post=False
        )
        if refused is not None:
            return refused
    # The bearer middleware runs for every route when auth is on, but only
    # /mcp requires a user; require one here too.
    if mcp._token_verifier is not None and _authenticated_user() is None:
        return refuse(
            "unauthorized",
            401,
            "send 'Authorization: Bearer <api_key>'",
            **{"WWW-Authenticate": "Bearer"},
        )
    try:
        store = await anyio.to_thread.run_sync(_image_store)
        if store is None:
            return refuse("uploads_disabled", 403, _UPLOADS_OFF[len("Error: ") :])
        length = request.headers.get("content-length")
        if length is None or not (length.isascii() and length.isdigit()):
            return refuse(
                "length_required",
                411,
                "Content-Length is required (curl -T FILE sends it)",
            )
        name = request.path_params["name"]
        query = request.query_params
        overwrite = query.get("overwrite", "").strip().lower() in _TRUE_WORDS
        caller = _image_caller()
        actor = _get_session_id()
        max_bytes = _get_config().mcp.max_upload_mb << 20
    except Exception as e:  # noqa: BLE001 - JSON, as for every other error
        # Before any audit context exists (e.g. the database won't open).
        logger.exception("Image upload setup failed")
        return refuse(
            "upload_failed", 500, f"could not start the upload: {type(e).__name__}"
        )

    def record(result: str, details: dict) -> None:
        audit.emit(
            store.db,
            action="image_upload",
            entity_type="image",
            entity_name=name,
            result=result,
            details=details,
            actor=actor,
            source="mcp",
        )

    upload = None
    try:
        upload = await anyio.to_thread.run_sync(
            lambda: store.begin_upload(
                name,
                int(length),
                caller,
                overwrite=overwrite,
                max_bytes=max_bytes,
                expected_sha256=query.get("sha256"),
            )
        )
        pending = bytearray()
        async for chunk in request.stream():
            pending += chunk
            if len(pending) >= _UPLOAD_WRITE_BYTES:
                data, pending = pending, bytearray()
                await anyio.to_thread.run_sync(upload.write, data)
        if pending:
            await anyio.to_thread.run_sync(upload.write, pending)
        result = await anyio.to_thread.run_sync(upload.commit)
    except ImageError as e:
        failure = (e, "forbidden" if e.status == 403 else "error", e.code)
    except ClientDisconnect:
        failure = (
            ImageError("disconnected", 400, "the client disconnected mid-upload"),
            "error",
            "disconnected",
        )
    except Exception as e:  # noqa: BLE001 - a JSON error and an audit row
        logger.exception("Image upload %r failed", name)
        failure = (
            ImageError(
                "upload_failed",
                500,
                f"could not store the image: {getattr(e, 'strerror', None) or e}",
            ),
            "error",
            type(e).__name__,
        )
    else:
        failure = None
    finally:
        if upload is not None:
            # Shielded: a cancelled request (shutdown, disconnect) must
            # still drop its temp file and free-space reservation.
            with anyio.CancelScope(shield=True):
                await anyio.to_thread.run_sync(upload.abort)
    if failure is not None:
        error, outcome, code = failure
        await anyio.to_thread.run_sync(
            record, outcome, {"error": code, "size": int(length)}
        )
        return JSONResponse(error.to_dict(), status_code=error.status)
    await anyio.to_thread.run_sync(
        record,
        "ok",
        {
            "size": result["size"],
            "sha256": result["sha256"],
            "replaced": result["replaced"],
        },
    )
    return JSONResponse(result, status_code=200 if result["replaced"] else 201)


# ---------------------------------------------------------------------------
# Claims (exclusive access coordination)
# ---------------------------------------------------------------------------


@mcp.resource("lab://claims")
def list_claims_resource() -> str:
    """All active claims with their metadata."""
    manager = _get_manager()
    claims = manager.list_active_claims()
    return json.dumps([c.to_dict() for c in claims], indent=2)


@mcp.resource("lab://claims/{sbc_name}")
def get_claim_resource(sbc_name: str) -> str:
    """Current claim on a specific SBC."""
    manager = _get_manager()
    claim = manager.get_active_claim(sbc_name)
    if claim is None:
        return json.dumps({"sbc_name": sbc_name, "claimed": False})
    return json.dumps({"sbc_name": sbc_name, "claimed": True, "claim": claim.to_dict()})


@mcp.resource("lab://claims/history/{sbc_name}")
def get_claim_history_resource(sbc_name: str) -> str:
    """Historical claims (released) for an SBC."""
    manager = _get_manager()
    history = manager.list_claim_history(sbc_name, limit=20)
    return json.dumps([c.to_dict() for c in history], indent=2)


@mcp.resource("lab://claims/metrics")
def get_claim_metrics_resource() -> str:
    """Aggregate claim statistics: totals by outcome, average duration."""
    manager = _get_manager()
    return json.dumps(manager.get_claim_metrics(), indent=2)


@mcp.resource("lab://activity/recent")
def get_recent_activity_resource() -> str:
    """Recent activity events across the lab."""
    manager = _get_manager()
    return json.dumps(audit.query_events(manager.db, limit=50), indent=2)


@mcp.resource("lab://activity/{sbc_name}")
def get_activity_for_sbc_resource(sbc_name: str) -> str:
    """Recent activity events for a specific SBC."""
    manager = _get_manager()
    return json.dumps(
        audit.query_events(manager.db, limit=50, sbc=sbc_name),
        indent=2,
    )


def _invalid_claim_text(exc, nothing_done: str) -> str:
    """The answer for an InvalidClaimTextError (#115)."""
    return json.dumps(
        {
            "error": exc.code,
            "field": exc.field,
            "message": f"{exc}. {nothing_done}",
        }
    )


@mcp.tool(annotations=TOOL_ANNOTATIONS["claim_sbc"])
@_with_mcp_activity
def claim_sbc(
    sbc_name: str,
    duration_minutes: int | None = None,
    reason: str = "",
    agent_name: str = "",
    context: dict | None = None,
    hold: str = "fixed",
    custody_id: str = "",
    acknowledge_nonfunctional: StrictBool = False,
    idle_timeout_minutes: int | None = None,
    ctx: Context | None = None,
) -> str:
    """Claim exclusive access to an SBC, for a duration or for this session.

    While claimed, mutating operations by other agents are blocked. A
    fixed claim lasts duration_minutes from your last call on the board
    (each one extends it) or renewal, and lapses if there is none for that
    long, e.g. while you work over SSH or on the host. For a task of
    unknown length, use hold="session".

    The result's "custody" says what labctl recorded about the board since
    your last claim on it ended: activity_since_your_release, and when
    true the holders since (with what they said when releasing, and the
    changes they declared with record_change: a list, or their count when
    the texts don't fit), actions outside any claim, last_fingerprint, and
    a warning if the last holder left it broken or ended without a
    statement. get_custody has the full record. Custody reports only
    activity recorded through labctl, not changes over SSH to the board's
    OS, direct ser2net connections, or at the bench: "no activity" means
    none on record, so compare the last fingerprint with the board before
    relying on what you remember.

    While you hold it you may change the board as your task needs: record
    each change with record_change, and leave it functional when you
    release it (release_sbc's statement). Pass the same custody_id on
    every claim of one task, across sessions.

    A board can require an acknowledgement (update_sbc
    custody_ack_required): after its last release said functional "no",
    a claim without acknowledge_nonfunctional=true is refused with
    error "nonfunctional_unacknowledged", last_release (who released it,
    when, what it said) and the custody block, and nothing is claimed.
    Read them, then claim again with acknowledge_nonfunctional=true; the
    acknowledgement is recorded in the activity log and the result says
    acknowledged_nonfunctional: true.

    Args:
        sbc_name: Name of the SBC to claim
        duration_minutes: How long to hold a fixed claim (default: the
            lab's claims.default_duration_minutes, 30 unless configured;
            must be within claims.min_duration_minutes..max_duration_minutes).
            Not used with hold="session".
        hold: "fixed" (default) or "session": keep the claim for as long as
            this MCP session lasts, however far apart your calls are. Over
            stdio the server keeps it alive and it ends with the session;
            over HTTP (API keys required) each tool call you make keeps it
            alive. Either way it expires after idle_timeout_minutes without
            a sign of life. Release it with release_sbc when done. Claiming a
            board you already hold switches its hold.
        reason: Human-readable reason, recorded in the audit log
            (optional; "no reason given" when omitted)
        agent_name: Self-declared agent identifier. Kept for later calls
            over stdio and per authenticated user over HTTP; an
            unauthenticated HTTP server uses it for this call only. Without
            one, the claim is recorded under the remembered or
            authenticated name, else "unnamed-..."; a lab with
            claims.require_agent_name refuses an unnamed claim.
        context: Optional metadata (git branch, ticket, etc.)
        custody_id: Who you are for custody, at most 128 characters
            (optional). Custody compares it with the holders of earlier
            claims; it grants no claim rights. Default: the custody_id you
            last used on this board in this MCP session (over HTTP, this
            client connection), else the session (connection) itself, so
            after a reconnect your own earlier work shows as activity.
            Pass the same value each time to keep one identity across
            sessions. Claiming a board you already hold keeps the claim's
            custody_id, and the result reports for it (with a note if you
            passed another): your own claim is never another holder to
            you. A later get_custody on this board without a custody_id
            reports for the identity this claim_sbc reported for (a refused
            claim, or a claim on another board, changes nothing).
        acknowledge_nonfunctional: true: you have read why the board was
            last released as not functional and claim it anyway (needed
            only where the board requires it; otherwise ignored). Default
            false. A JSON boolean only: a string ("true", "yes") or a
            number is refused and nothing is claimed.
        idle_timeout_minutes: With hold="session": how long the claim
            outlasts the last sign of life from this session, e.g. 180
            when you will be off labctl's tools for hours over HTTP
            (default: claims.session_timeout_minutes, 30 unless configured;
            within claims.min_duration_minutes..max_duration_minutes).
            Claiming a board you hold with hold="session" again keeps a
            timeout longer than the default unless you give another. A
            fixed claim's idle timeout is its duration_minutes.

    A reason or agent_name with a lone surrogate, which has no UTF-8 form,
    is refused (invalid_claim_text, naming the field) and nothing is
    claimed.
    """
    from labctl.core.models import (
        ClaimConflict,
        ClaimError,
        ClaimNotFoundError,
        InvalidClaimTextError,
        InvalidCustodyIdError,
        NonfunctionalUnacknowledgedError,
        NotClaimantError,
        UnknownSBCError,
        check_claim_text,
        validate_custody_id,
    )

    # Over MCP the SDK refuses a non-boolean first (StrictBool); this
    # guards a direct call of the function.
    if not isinstance(acknowledge_nonfunctional, bool):
        return json.dumps(
            {
                "error": "invalid_acknowledge_nonfunctional",
                "message": (
                    "acknowledge_nonfunctional must be true or false. "
                    "Nothing was claimed."
                ),
            }
        )
    # Checked first: an invalid custody_id claims (and remembers) nothing.
    try:
        custody_id = validate_custody_id(custody_id)
    except InvalidCustodyIdError as exc:
        return json.dumps(
            {"error": "invalid_custody_id", "message": f"{exc}. Nothing was claimed."}
        )
    # So is text that can't be stored, before agent_name is remembered.
    try:
        check_claim_text(reason=reason, agent_name=agent_name)
    except InvalidClaimTextError as exc:
        return _invalid_claim_text(exc, "Nothing was claimed.")

    call_name = agent_name.strip() if isinstance(agent_name, str) else ""
    if call_name:
        _set_agent_name(call_name)
        _remember_connection_name(ctx, call_name)

    config = _get_config()
    hold = hold or "fixed"
    if isinstance(hold, str):
        hold = hold.strip().lower()
    if hold not in ("fixed", "session"):
        return json.dumps(
            {
                "error": "invalid_hold",
                "message": f'hold must be "fixed" or "session", not {hold!r}',
            }
        )
    if hold == "session" and _SESSION_KIND == "mcp-http" and not _authenticated_user():
        return json.dumps(
            {
                "error": "session_hold_unavailable",
                "message": (
                    'hold="session" needs a session that identifies you: this '
                    "HTTP server has no authentication, so its clients can't "
                    "be told apart. Use a fixed claim (duration_minutes, "
                    "renewed as needed), or connect over stdio or with an API "
                    "key."
                ),
            }
        )
    if config.claims.require_agent_name and not _has_agent_name(call_name):
        return json.dumps(
            {
                "error": "agent_name_required",
                "message": (
                    "This lab requires claims to name the agent "
                    "(claims.require_agent_name): call claim_sbc again with "
                    'agent_name="<who you are>"'
                ),
            }
        )
    if idle_timeout_minutes is not None:
        low = config.claims.min_duration_minutes
        high = config.claims.max_duration_minutes
        if hold != "session":
            return json.dumps(
                {
                    "error": "idle_timeout_needs_session",
                    "message": (
                        'idle_timeout_minutes goes with hold="session". A fixed '
                        "claim's idle timeout is its duration_minutes: each "
                        "call on the board starts it again. Nothing was claimed."
                    ),
                }
            )
        if not low <= idle_timeout_minutes <= high:
            return json.dumps(
                {
                    "error": "idle_timeout_out_of_bounds",
                    "message": (
                        f"idle_timeout_minutes {idle_timeout_minutes} is outside "
                        f"[{low}, {high}] (claims.min_duration_minutes, "
                        "claims.max_duration_minutes). Nothing was claimed."
                    ),
                }
            )
    notes = {}
    if hold == "session":
        if duration_minutes is not None:
            notes["note"] = (
                'duration_minutes is not used with hold="session": the claim '
                "lasts while this session does"
            )
        duration_minutes = (
            idle_timeout_minutes
            if idle_timeout_minutes is not None
            else config.claims.session_timeout_minutes
        )
    elif duration_minutes is None:
        duration_minutes = config.claims.default_duration_minutes
    duration_s = duration_minutes * 60
    min_s = config.claims.min_duration_minutes * 60
    max_s = config.claims.max_duration_minutes * 60
    if hold == "fixed" and (duration_s < min_s or duration_s > max_s):
        return json.dumps(
            {
                "error": "duration_out_of_bounds",
                "message": (
                    f"Duration {duration_minutes}m is outside "
                    f"[{config.claims.min_duration_minutes}m, "
                    f"{config.claims.max_duration_minutes}m]"
                ),
            }
        )

    manager = _get_manager()
    claim_args = dict(
        sbc_name=sbc_name,
        agent_name=_get_agent_name(call_name),
        session_id=_get_session_id(),
        session_kind=_SESSION_KIND,
        duration_seconds=duration_s,
        reason=reason or "no reason given",
        context=context,
        grace_seconds=config.claims.grace_period_seconds,
        owner=_authenticated_user(),
        hold=hold,
        custody_id=custody_id,
        # A bare claim_sbc uses the custody_id you last used on this board
        # (as a bare get_custody does), else this session's default.
        default_custody_id=_given_custody_id(ctx, sbc_name) or _default_custody_id(ctx),
        acknowledge_nonfunctional=acknowledge_nonfunctional,
    )

    def nonfunctional_refusal(exc: NonfunctionalUnacknowledgedError) -> str:
        """``nonfunctional_unacknowledged`` (#84 §7): the board requires
        an acknowledgement after its last release said functional "no".
        Recorded as a claim refusal. The custody block is the one a
        successful claim would have reported (its identity: the given
        custody_id, else the one kept for the board, else the default);
        nothing is remembered, as the caller neither claimed nor found the
        board held. A failed custody lookup leaves the refusal standing."""
        _record_refusal(
            manager,
            sbc_name,
            "nonfunctional_unacknowledged",
            released_claim=exc.release.claim_id,
        )
        identity, _ = _custody_identity_and_note(
            sbc_name, ctx, custody_id=custody_id, claim=None
        )
        return json.dumps(
            {
                "error": "nonfunctional_unacknowledged",
                "message": exc.message_for("acknowledge_nonfunctional=true"),
                "sbc_name": sbc_name,
                "last_release": exc.release.to_dict(),
                "custody": _custody_block(sbc_name, identity),
            }
        )

    def claimed(status: str, claim, **extra) -> str:
        """The success result: the claim, the caller's custody block, and
        for a session claim how it is kept.

        The block is for the caller's identity on the board
        (_custody_identity): the claim's custody_id when the claim is the
        caller's own; else, for another session's claim of the same user
        (D015), the given custody_id, the one kept for the board, or the
        default, so it still gets what happened since *its* last release.
        That identity is kept for later bare calls on the board (until a
        claim that succeeds uses another); a bare claim keeps it. If the
        custody lookup fails, the claim still stands: ``custody`` says why
        it is missing."""
        payload = {"status": status, "sbc_name": sbc_name, "claim": claim.to_dict()}
        payload.update(extra)
        if claim.acknowledged_release is not None:
            # Only when the acknowledgement was needed (#84 §7).
            payload["acknowledged_nonfunctional"] = True
        identity, not_applied = _custody_identity_and_note(
            sbc_name, ctx, custody_id=custody_id, claim=claim
        )
        default = _default_custody_id(ctx)
        _remember_custody_id(ctx, sbc_name, None if identity == default else identity)
        payload["custody"] = _custody_block(sbc_name, identity)
        if claim.session_held:
            payload["session_hold"] = _session_hold_text(claim)
        kept = []
        if notes:
            kept.append(notes["note"])
        if not_applied:
            # Re-claiming a held claim keeps its custody_id, as it keeps its
            # reason.
            kept.append(not_applied)
        if kept:
            payload["note"] = " ".join(kept)
        return json.dumps(payload)

    def shared_hardware_refusal():
        """Refuse a new claim the board's own holder or another user's
        claim on a board sharing its hardware stops (see
        ResourceManager.new_claim_conflict)."""
        if not config.claims.enabled:
            return None
        claim = manager.new_claim_conflict(
            sbc_name, _caller_actor(), config.claims.grace_period_seconds
        )
        return _claimed_error(sbc_name, claim) if claim is not None else None

    def grant():
        refusal = shared_hardware_refusal()
        if refusal:
            return None, refusal
        return manager.claim_sbc(**claim_args), None

    try:
        # Your own active claim is renewed (below) without re-checking
        # boards that share its hardware; anything else is a new claim.
        open_claim = manager.get_open_claim(sbc_name)
        if (
            open_claim is not None
            and open_claim.is_active
            and _caller_actor().holds(open_claim)
        ):
            raise ClaimConflict(open_claim)
        claim, shared_err = grant()
        if shared_err:
            return shared_err
    except UnknownSBCError:
        return json.dumps(
            {"error": "unknown_sbc", "message": f"SBC '{sbc_name}' not found"}
        )
    except NonfunctionalUnacknowledgedError as exc:
        return nonfunctional_refusal(exc)
    except ClaimConflict as exc:
        if not _caller_actor().holds(exc.claim):
            return _claimed_error(sbc_name, exc.claim)
        # Already yours (e.g. from your previous session or a server
        # restart): renew it for the duration asked, so a claim adopted
        # with minutes left doesn't lapse mid-task. A session claim keeps
        # a longer idle timeout than the lab's default unless another is
        # given (#134), within today's maximum: the lab's settings may have
        # changed since it was made.
        if (
            hold == "session"
            and idle_timeout_minutes is None
            and exc.claim.session_held
        ):
            duration_s = min(max(exc.claim.duration_seconds, duration_s), max_s)
        try:
            renewed = manager.renew_claim(
                sbc_name,
                _get_session_id(),
                duration_seconds=duration_s,
                owner=_authenticated_user(),
                hold=hold,
            )
        except ClaimNotFoundError:
            # It lapsed between the two calls: the board is free now.
            try:
                claim, shared_err = grant()
            except ClaimConflict as again:
                return _claimed_error(sbc_name, again.claim)
            except NonfunctionalUnacknowledgedError as refused:
                return nonfunctional_refusal(refused)
            except ClaimError as claim_exc:
                return json.dumps({"error": "claim_failed", "message": str(claim_exc)})
            if shared_err:
                return shared_err
            return claimed("claimed", claim)
        except NotClaimantError:
            # It lapsed and someone else claimed the board meanwhile.
            current = manager.get_active_claim(sbc_name)
            if current is not None:
                return _claimed_error(sbc_name, current)
            return json.dumps(
                {"error": "renew_failed", "message": "Claim changed; retry"}
            )
        except ClaimError as renew_exc:
            return json.dumps({"error": "renew_failed", "message": str(renew_exc)})
        _adopt_claim(ctx, renewed, custody_id=custody_id)
        return claimed(
            "already_claimed",
            renewed,
            message=(
                "You already held this claim; it is now held for this "
                "session (its original reason is kept)."
                if renewed.session_held
                else "You already held this claim; it now runs for the "
                "requested duration (its original reason is kept)."
            ),
        )

    return claimed("claimed", claim)


def _session_hold_text(claim) -> str:
    """How this transport keeps session ``claim``, for claim_sbc's result."""
    window = claim.duration_seconds // 60
    if _SESSION_KIND == "mcp-http":
        return (
            "Held while you keep using this server: each tool call you make "
            f"keeps it, and it expires after {window} min without one. A "
            "server restart doesn't end it: it stays yours. Release it with "
            "release_sbc when done."
        )
    return (
        "Held while this MCP session lasts: the server keeps it alive and "
        "ends it when the session ends, with no release statement (if the "
        f"server stops without ending it, it expires {window} min later). "
        "Release it with release_sbc when done."
    )


@mcp.tool(annotations=TOOL_ANNOTATIONS["release_sbc"])
@_with_mcp_activity
def release_sbc(
    sbc_name: str,
    summary: str = "",
    functional_state: str = "",
    functional: str = "",
    fingerprint: dict | None = None,
) -> str:
    """Release a claim held by the calling session.

    Only the claimant can release it via this tool: the session that
    created the claim or, over authenticated HTTP, the same user.

    Say what you leave behind: the next holder's claim_sbc shows it in
    its custody block, with the changes you declared with record_change
    (record any you haven't before releasing: afterwards you hold no
    claim to record them on). Leave the board functional if you can.
    labctl also records the state it knows (power, relays, SD card
    position, image flashed) without probing the board.
    Custody reports only activity recorded through labctl, not changes
    over SSH to the board's OS, direct ser2net connections, or at the
    bench, so a fingerprint the next holder can check against the board
    is worth more than a summary.

    Args:
        sbc_name: Name of the SBC to release
        summary: What you did to the board (optional; at most 2048 bytes
            as UTF-8)
        functional_state: What the board does now at power-on (optional;
            at most 1024 bytes)
        functional: "yes", "no" (you know you left it broken) or
            "unknown" (default)
        fingerprint: Facts the next holder can check, as string keys and
            string values, e.g. {"uname -r": "6.6.1", "/etc/os-release
            VERSION_ID": "12"} (optional; at most 32 keys and 2048 bytes as
            compact JSON)

    The three texts are strings, taken as given (leave one out, or send
    "", for none; null is refused by the MCP argument validation).
    An invalid statement is refused (invalid_release_statement, naming
    the field) and nothing is released: fix it and call again.
    """
    from labctl.core.models import (
        ClaimNotFoundError,
        InvalidReleaseStatementError,
        NotClaimantError,
        ReleaseStatement,
        UnknownSBCError,
    )

    try:
        statement = ReleaseStatement(
            summary=summary,
            functional_state=functional_state,
            functional=functional or None,
            fingerprint=fingerprint,
        )
    except InvalidReleaseStatementError as exc:
        return json.dumps(
            {
                "error": "invalid_release_statement",
                "field": exc.field,
                "message": f"{exc}. Nothing was released.",
            }
        )

    manager = _get_manager()
    test = _boot_test_on(manager, sbc_name)
    if (
        test is not None
        and test.sbc_id == manager.get_sbc_by_name(sbc_name).id
        and _own(test)
    ):
        return _board_busy(test, sbc_name)
    try:
        released = manager.release_claim(
            sbc_name,
            _get_session_id(),
            owner=_authenticated_user(),
            released_by=_get_agent_name(),
            statement=statement,
        )
    except UnknownSBCError:
        return json.dumps(
            {"error": "unknown_sbc", "message": f"SBC '{sbc_name}' not found"}
        )
    except ClaimNotFoundError:
        return json.dumps(
            {
                "error": "claim_not_found",
                "message": f"No active claim on '{sbc_name}'",
            }
        )
    except NotClaimantError:
        if _RECORD_REFUSALS.get():
            manager.record_not_claimant(sbc_name, _CURRENT_TOOL.get())
        return json.dumps(
            {
                "error": "not_claimant",
                "message": f"You don't hold the claim on '{sbc_name}'",
            }
        )

    result = {
        "status": "released",
        "sbc_name": sbc_name,
        "statement": released.statement_dict(),
        "observed": released.release_observed,
    }
    ended = _end_released_captures(released.sbc_id)
    if ended:
        result["captures_ended"] = ended
    return json.dumps(result)


# record_change's text arguments. Each annotation is exactly ``str`` as
# the SDK sees it (Annotated metadata is kept apart by pydantic): for any
# other annotation the SDK runs json.loads on a string argument first and
# keeps a parsed null, list or object, so a description such as
# '{"BootOrder": "0001"}' or '[]' would be mangled before labctl saw it.
# The cost (owner's decision, #86 review 5): a missing, null or non-string
# value gets the SDK's own validation error rather than invalid_category
# or invalid_change; a wrong category string still gets invalid_category.
_ChangeCategoryArg = Annotated[
    str,
    Field(
        description=(
            "One of: software, boot, storage, firmware, config, hardware, other"
        ),
        json_schema_extra={"enum": [c.value for c in ChangeCategory]},
    ),
]
_ChangeDescriptionArg = Annotated[
    str, Field(description="What you changed (at most 1024 bytes as UTF-8)")
]
_RevertHintArg = Annotated[
    str,
    Field(
        description=("How to undo it (optional; blank means none; at most 1024 bytes)")
    ),
]


@mcp.tool(annotations=TOOL_ANNOTATIONS["record_change"])
@_with_mcp_activity
def record_change(
    sbc_name: str,
    category: _ChangeCategoryArg,
    description: _ChangeDescriptionArg,
    revert_hint: _RevertHintArg = "",
) -> str:
    """Declare a change you made to an SBC you hold, for its next holders.

    You may change a board as your task needs (install packages, edit boot
    entries, write images); record each change as you make it. Later
    claimants see your declared changes under your claim in their
    claim_sbc custody block and in get_custody, so they know what to
    check or undo. Declarations are append-only and kept as long as your
    claim's record. Needs your active claim on the board (the session
    that claimed it or, over authenticated HTTP, the same user); a
    custody_id is not enough. labctl doesn't check what you declare: it
    only records it.

    Args:
        sbc_name: Name of the SBC (you must hold its claim)
        category: One of "software" (packages, services, files on the
            board's OS), "boot" (boot entries, boot order, bootloader
            config), "storage" (images written, partitions, filesystems),
            "firmware", "config" (network or other settings), "hardware"
            (cables, attached peripherals), "other"
        description: What you changed (at most 1024 bytes as UTF-8)
        revert_hint: How to undo it, e.g. "apt remove ollama" (optional;
            blank means none; at most 1024 bytes)

    All three are strings, recorded as given. A missing or non-string
    category or description is refused by the MCP argument validation,
    and so is a null revert_hint: leave it out (or send "") for none.

    Refused, with nothing recorded: invalid_category (a category not in
    the list; the result lists valid_categories), invalid_change (blank
    or over-long text, or text with a lone surrogate, which has no UTF-8
    form; naming the field), claim_not_found
    (no active claim: claim the board first), not_claimant (someone else
    holds it), too_many_changes (100 per claim: summarize the rest in
    release_sbc's summary).
    """
    from labctl.core.models import (
        ClaimNotFoundError,
        InvalidCategoryError,
        InvalidChangeError,
        NotClaimantError,
        TooManyChangesError,
        UnknownSBCError,
    )

    manager = _get_manager()
    try:
        change = manager.record_change(
            sbc_name,
            _get_session_id(),
            category,
            description,
            revert_hint,
            owner=_authenticated_user(),
        )
    except InvalidCategoryError as exc:
        return json.dumps(
            {
                "error": exc.code,
                "field": exc.field,
                "message": f"{exc}. Nothing was recorded.",
                "valid_categories": exc.valid_categories,
            }
        )
    except InvalidChangeError as exc:
        return json.dumps(
            {
                "error": exc.code,
                "field": exc.field,
                "message": f"{exc}. Nothing was recorded.",
            }
        )
    except UnknownSBCError:
        return json.dumps(
            {"error": "unknown_sbc", "message": f"SBC '{sbc_name}' not found"}
        )
    except ClaimNotFoundError:
        return json.dumps(
            {
                "error": "claim_not_found",
                "message": (
                    f"No active claim on '{sbc_name}': claim it with "
                    "claim_sbc before recording changes"
                ),
            }
        )
    except NotClaimantError:
        if _RECORD_REFUSALS.get():
            manager.record_not_claimant(sbc_name, _CURRENT_TOOL.get())
        return json.dumps(
            {
                "error": "not_claimant",
                "message": f"You don't hold the claim on '{sbc_name}'",
            }
        )
    except TooManyChangesError as exc:
        return json.dumps(
            {
                "error": exc.code,
                "message": exc.text("release_sbc's summary")
                + ". Nothing was recorded.",
                "limit": exc.limit,
            }
        )
    _note_claim_board(sbc_name)
    return json.dumps(
        {"status": "recorded", "sbc_name": sbc_name, "change": change.to_dict()}
    )


@mcp.tool(annotations=TOOL_ANNOTATIONS["renew_sbc_claim"])
@_with_mcp_activity
def renew_sbc_claim(
    sbc_name: str,
    duration_minutes: int | None = None,
    ctx: Context | None = None,
) -> str:
    """Extend an active claim. Bounded by config max_duration.

    Args:
        sbc_name: Name of the SBC whose claim to renew
        duration_minutes: New duration (omit to keep current)
    """
    from labctl.core.models import (
        ClaimNotFoundError,
        NotClaimantError,
        UnknownSBCError,
    )

    config = _get_config()
    duration_s = duration_minutes * 60 if duration_minutes is not None else None
    manager = _get_manager()
    try:
        # A session claim doesn't take the duration (it is only
        # heartbeated, with a note), so the bound is for fixed claims.
        current = manager.get_active_claim(sbc_name)
        session_claim = (
            current is not None
            and current.session_held
            and _caller_actor().holds(current)
        )
        max_s = config.claims.max_duration_minutes * 60
        if duration_s is not None and not session_claim and duration_s > max_s:
            return json.dumps(
                {
                    "error": "duration_out_of_bounds",
                    "message": (
                        f"Duration {duration_minutes}m exceeds "
                        f"max {config.claims.max_duration_minutes}m"
                    ),
                }
            )
        claim = manager.renew_claim(
            sbc_name,
            _get_session_id(),
            duration_seconds=duration_s,
            owner=_authenticated_user(),
        )
        _adopt_claim(ctx, claim)
        if claim.session_held and duration_s is not None:
            renew_note = {
                "note": (
                    "This claim is held for your session, so duration_minutes "
                    'was not applied; claim_sbc(..., hold="fixed", '
                    "duration_minutes=...) switches it to a fixed claim."
                )
            }
        else:
            renew_note = {}
    except UnknownSBCError:
        return json.dumps(
            {"error": "unknown_sbc", "message": f"SBC '{sbc_name}' not found"}
        )
    except ClaimNotFoundError:
        return json.dumps(
            {
                "error": "claim_not_found",
                "message": f"No active claim on '{sbc_name}'",
            }
        )
    except NotClaimantError:
        if _RECORD_REFUSALS.get():
            manager.record_not_claimant(sbc_name, _CURRENT_TOOL.get())
        return json.dumps(
            {
                "error": "not_claimant",
                "message": f"You don't hold the claim on '{sbc_name}'",
            }
        )

    return json.dumps(
        {
            "status": "renewed",
            "sbc_name": sbc_name,
            "claim": claim.to_dict(),
            **renew_note,
        }
    )


@mcp.tool(annotations=TOOL_ANNOTATIONS["list_claims"])
@_with_mcp_activity
def list_claims() -> str:
    """List all active claims across the lab."""
    manager = _get_manager()
    claims = manager.list_active_claims()
    return json.dumps({"active_claims": [c.to_dict() for c in claims]}, indent=2)


@mcp.tool(annotations=TOOL_ANNOTATIONS["get_claim"])
@_with_mcp_activity
def get_claim(sbc_name: str) -> str:
    """Get the current active claim on an SBC, including pending requests.

    When a claim of yours on it has lapsed (expired, force-released, or
    its session ended) and nobody has claimed it since, claim_status says
    so.

    Args:
        sbc_name: Name of the SBC to check
    """
    from labctl.core.models import UnknownSBCError

    _note_claim_board(sbc_name)
    manager = _get_manager()
    try:
        claim = manager.get_active_claim(sbc_name)
    except UnknownSBCError:
        return json.dumps(
            {"error": "unknown_sbc", "message": f"SBC '{sbc_name}' not found"}
        )
    if claim is None:
        return json.dumps({"sbc_name": sbc_name, "claimed": False})
    return json.dumps({"sbc_name": sbc_name, "claimed": True, "claim": claim.to_dict()})


@mcp.tool(annotations=TOOL_ANNOTATIONS["get_custody"])
@_with_mcp_activity
def get_custody(
    sbc_name: str,
    custody_id: str = "",
    since: str = "",
    ctx: Context | None = None,
) -> str:
    """What labctl recorded about an SBC since your last claim on it ended.

    The full custody record that claim_sbc's "custody" summarizes:
    activity_since_your_release; baseline (when your last claim on it
    ended, or since); history_complete (false when there is no such claim,
    or it is older than the history labctl keeps: assume anything
    happened); holders_since (every claim by someone else since, newest
    first, with how it ended, its release statement and the state labctl
    recorded at the release, and its changes: what it declared with
    record_change, in order); actions_since (actions on the board, or on
    hardware it shares, made outside those claims, counted per actor);
    actions_by_period (the same actions placed in time, newest first:
    each holder's window and the gaps between, {from, to, during,
    actions}, and one with time_unknown for actions whose recorded time
    can't be read); last_fingerprint (from the board's most recent release); and a
    warning when the last holder left it broken or ended without a
    statement.

    It lists every holder since your baseline, or since the retention
    horizon (30 days unless configured) without one: on a busy board
    with no earlier claim of yours that can be thousands. Pass since to
    narrow it; there is no paging.

    Custody reports only activity recorded through labctl, not changes
    over SSH to the board's OS, direct ser2net connections, or at the
    bench: "no activity" means none on record, so compare the last
    fingerprint with the board before relying on what you remember.

    Args:
        sbc_name: Name of the SBC
        custody_id: Whose custody to report (default: yours on this
            board, as claim_sbc reports it: your open claim's custody_id
            when you hold it, else the custody_id you last used on the
            board in a successful claim_sbc (a bare claim_sbc keeps it),
            else this session's default)
        since: ISO-8601 timestamp (with an offset, or UTC) to report from
            instead of your last release (blank: none)
    """
    from labctl.core.models import InvalidCustodyIdError, UnknownSBCError

    _note_claim_board(sbc_name)
    if custody_id is None or (isinstance(custody_id, str) and not custody_id.strip()):
        custody_id = _custody_identity(sbc_name, ctx)
    if isinstance(since, str) and not since.strip():
        since = None  # blank means none, as a blank custody_id does
    try:
        block = _get_manager().get_custody(
            sbc_name,
            custody_id,
            since=since,
            full=True,
            retention_days=_custody_retention_days(),
        )
    except UnknownSBCError:
        return json.dumps(
            {"error": "unknown_sbc", "message": f"SBC '{sbc_name}' not found"}
        )
    except InvalidCustodyIdError as exc:  # a ValueError: caught first
        return json.dumps({"error": "invalid_custody_id", "message": str(exc)})
    except ValueError as exc:
        return json.dumps({"error": "invalid_since", "message": str(exc)})
    return json.dumps({"sbc_name": sbc_name, **block})


@mcp.tool(annotations=TOOL_ANNOTATIONS["claim_history"])
@_with_mcp_read_activity
def claim_history(sbc_name: str) -> str:
    """List an SBC's last 20 ended claims, newest first, yours included,
    with how each ended and its release statement (read-only).

    For what happened since your own last claim, use get_custody.

    Args:
        sbc_name: Name of the SBC
    """
    from labctl.core.models import UnknownSBCError

    _note_claim_board(sbc_name)
    try:
        return get_claim_history_resource(sbc_name)
    except UnknownSBCError:
        return _unknown_sbc(sbc_name)


@mcp.tool(annotations=TOOL_ANNOTATIONS["claim_metrics"])
@_with_mcp_read_activity
def claim_metrics() -> str:
    """Claim statistics for the whole lab: totals by how claims ended, and
    their average duration (read-only)."""
    return get_claim_metrics_resource()


@mcp.tool(annotations=TOOL_ANNOTATIONS["activity_list"])
@_with_mcp_read_activity
def activity_list(sbc_name: str = "") -> str:
    """List the last 50 activity events (who did what, when), newest
    first, across the lab or for one SBC (read-only).

    Args:
        sbc_name: Only events recorded for this SBC, or omit for all.
    """
    if not sbc_name:
        return get_recent_activity_resource()
    _note_claim_board(sbc_name)
    events = get_activity_for_sbc_resource(sbc_name)
    # A removed board's events stay readable by its name.
    if not json.loads(events) and not _get_manager().get_sbc_by_name(sbc_name):
        return _unknown_sbc(sbc_name)
    return events


@mcp.tool(annotations=TOOL_ANNOTATIONS["request_sbc_release"])
@_with_mcp_activity
def request_sbc_release(sbc_name: str, reason: str) -> str:
    """Politely ask the current claimant to release an SBC.

    Non-binding — the claimant decides whether to act.

    Args:
        sbc_name: Name of the SBC
        reason: Why you need the SBC
    """
    from labctl.core.models import (
        ClaimNotFoundError,
        InvalidClaimTextError,
        UnknownSBCError,
    )

    manager = _get_manager()
    try:
        manager.record_release_request(
            sbc_name, requested_by=_get_agent_name(), reason=reason
        )
    except InvalidClaimTextError as exc:
        return _invalid_claim_text(exc, "Nothing was recorded.")
    except UnknownSBCError:
        return json.dumps(
            {"error": "unknown_sbc", "message": f"SBC '{sbc_name}' not found"}
        )
    except ClaimNotFoundError:
        return json.dumps(
            {
                "error": "claim_not_found",
                "message": f"No active claim on '{sbc_name}'",
            }
        )

    return json.dumps({"status": "request_recorded", "sbc_name": sbc_name})


def _force_release_refusal(sbc_name: str) -> str | None:
    """The not_operator answer for a caller who may not force-release
    (recorded when there is a claim to release), or None."""
    if _caller_is_operator():
        return None
    if _RECORD_REFUSALS.get():
        _get_manager().record_override_refusal(sbc_name, _CURRENT_TOOL.get())
    return json.dumps(
        {
            "error": "not_operator",
            "sbc_name": sbc_name,
            "message": (
                "Only operators may force-release a claim; your user "
                "has role 'agent'."
            ),
            "hints": ["Ask the holder with request_sbc_release"],
        }
    )


def _force_release_preview(arguments: dict) -> None:
    """Refuse a non-operator on the first call, not after a confirm_token
    (so the attempt is answered, and recorded, as a refusal); nor hand out
    a token for a reason that can't be stored."""
    from labctl.core.models import InvalidClaimTextError, check_claim_text

    refusal = _force_release_refusal(arguments.get("sbc_name"))
    if refusal:
        raise _PreviewRefusal(refusal)
    try:
        check_claim_text(reason=arguments.get("reason"))
    except InvalidClaimTextError as exc:
        raise _PreviewRefusal(_invalid_claim_text(exc, "Nothing was released."))
    return None


_CONFIRM_PREVIEWS["force_release_sbc"] = _force_release_preview


@mcp.tool(annotations=TOOL_ANNOTATIONS["force_release_sbc"])
@_with_mcp_activity
def force_release_sbc(sbc_name: str, reason: str) -> str:
    """Operator override — forcibly release an active claim.

    Should only be used when normal release is blocked (dead agent,
    emergency).

    Args:
        sbc_name: Name of the SBC
        reason: Why the override is needed (logged prominently)
    """
    from labctl.core.models import (
        ClaimNotFoundError,
        InvalidClaimTextError,
        UnknownSBCError,
    )

    refusal = _force_release_refusal(sbc_name)
    if refusal:
        return refusal

    manager = _get_manager()
    try:
        released = manager.force_release_claim(
            sbc_name, reason, released_by=_authenticated_user() or _get_agent_name()
        )
    except InvalidClaimTextError as exc:
        return _invalid_claim_text(exc, "Nothing was released.")
    except UnknownSBCError:
        return json.dumps(
            {"error": "unknown_sbc", "message": f"SBC '{sbc_name}' not found"}
        )
    except ClaimNotFoundError:
        return json.dumps(
            {
                "error": "claim_not_found",
                "message": f"No active claim on '{sbc_name}'",
            }
        )

    return json.dumps(
        {
            "status": "force_released",
            "sbc_name": sbc_name,
            "was_held_by": released.agent_name,
        }
    )


# ---------------------------------------------------------------------------
# Actuator tools (Phase 7)
# ---------------------------------------------------------------------------
#
# Tool layering matches docs/SPEC_actuators.md:
#
#   actuator_*    — provisioning. Privileged: these are the tools that
#                   could let an agent bypass the binding layer
#                   (raw set_channel writes). Surface them but document
#                   the risk; transport-level scoping is the operator's
#                   responsibility for v1.
#   bind / unbind — config management. Mutates DB only.
#   bindings_*    — read-only inspection.
#   actuate / release / press
#                 — the binding-mediated verbs. Claim-gated on the
#                   target SBC, like every other mutating SBC operation.
#   enter_recovery / exit_recovery
#                 — power-aware composites. Claim-gated.


def _actuator_to_dict(actuator) -> dict:
    return actuator.to_dict(include_ids=False)


def _binding_to_dict(binding) -> dict:
    return binding.to_dict(include_ids=False)


def _admin_actuator_ops_allowed() -> bool:
    """Whether the privileged actuator_* tools are enabled in config.

    Defaults to False — operators flip mcp.allow_admin_actuator_ops in
    config.yaml when running MCP behind a trusted transport. Direct
    `actuator_set` would otherwise let an agent bypass the binding
    layer's safety checks (verb/shape congruence, polarity, etc.).
    """
    try:
        return bool(_get_config().mcp.allow_admin_actuator_ops)
    except Exception as e:  # noqa: BLE001
        # Fail closed: any config-load error is treated as "gate disabled".
        # Logged at debug so operators have a breadcrumb if all admin tools
        # silently refuse work because config.yaml is malformed.
        logger.debug(
            "admin_actuator_ops gate defaulting to False (config load failed): %s",
            e,
        )
        return False


# Allow-list of device-path prefixes for ``actuator_add`` over MCP.
# Operators can extend by symlinking custom paths under one of these.
_ACTUATOR_DEVICE_PATH_PREFIXES = (
    "/dev/lab/",
    "/dev/serial/by-id/",
    "/dev/ttyUSB",
    "/dev/ttyACM",
)


def _validate_actuator_device_path(device_path: str) -> Optional[str]:
    """Return an error message if ``device_path`` is suspicious, else None.

    A hostile MCP caller could try to point ``actuator_add`` at
    ``/dev/disk/...``, ``/etc/...``, etc. The allow-list keeps the
    surface area to USB-serial paths labctl actually uses.

    Two layers of defense against path-traversal tricks:
      * Reject any input containing ``..`` outright. Real USB-serial
        paths never contain it; an attacker passing
        ``/dev/ttyUSB../disk/foo`` (where ``ttyUSB..`` is a single
        component, so normpath doesn't collapse it) is stopped here.
      * Normalize before the allow-list check so
        ``/dev/lab/../etc/passwd`` collapses to ``/etc/passwd`` and
        fails the prefix match.
    """
    if not device_path:
        return None  # device_path is optional; nothing to validate
    if ".." in device_path:
        return (
            f"device_path {device_path!r} contains '..' "
            f"(path traversal not allowed)"
        )
    normalized = os.path.normpath(device_path)
    if any(normalized.startswith(p) for p in _ACTUATOR_DEVICE_PATH_PREFIXES):
        return None
    return (
        f"device_path {device_path!r} not under any of the allowed "
        f"prefixes: {', '.join(_ACTUATOR_DEVICE_PATH_PREFIXES)}"
    )


@mcp.tool(annotations=TOOL_ANNOTATIONS["actuator_list"])
@_with_mcp_activity
def actuator_list() -> str:
    """List provisioned actuators (read-only)."""
    manager = _get_manager()
    return json.dumps(
        [_actuator_to_dict(a) for a in manager.list_actuators()],
        indent=2,
    )


@mcp.tool(annotations=TOOL_ANNOTATIONS["actuator_probe"])
@_with_mcp_activity
def actuator_probe(name: str) -> str:
    """Probe an actuator for reachability (read-only).

    Records last_probe_at / last_probe_result on the actuator row.

    Args:
        name: Actuator name.
    """
    from labctl.actuators.runtime import probe_actuator

    manager = _get_manager()
    actuator = manager.get_actuator_by_name(name)
    if not actuator:
        return f"Error: actuator '{name}' not found"
    outcome = probe_actuator(actuator)
    manager.record_actuator_probe(actuator.id, outcome.result.value)
    return json.dumps(
        {"actuator": name, "result": outcome.result.value, "detail": outcome.detail}
    )


@mcp.tool(annotations=TOOL_ANNOTATIONS["actuator_add"])
@_with_mcp_activity
def actuator_add(
    name: str,
    driver: str,
    device_path: str = "",
    vid: str = "",
    pid: str = "",
    serial_no: str = "",
    channels: int = 1,
) -> str:
    """Register a new actuator (PRIVILEGED — gated by config).

    Privileged: requires ``mcp.allow_admin_actuator_ops: true`` in
    ``/etc/labctl/config.yaml``. Direct access lets an agent bypass the
    binding layer with raw `actuator_set` writes; the gate keeps that
    behind an explicit operator opt-in.

    ``device_path`` is validated against an allow-list of USB-serial
    prefixes (``/dev/lab/``, ``/dev/serial/by-id/``, ``/dev/ttyUSB*``,
    ``/dev/ttyACM*``) to refuse obviously dodgy targets.

    Args:
        name: Stable actuator name (e.g. "usbrelay-rack1-a").
        driver: Driver implementation. v1: "lcus1_serial".
        device_path: Device path hint (e.g. "/dev/lab/relay-rack1-a").
        vid, pid, serial_no: Optional USB identity hints.
        channels: Number of channels on the device (default 1).
    """
    from labctl.actuators import get_driver
    from labctl.core.models import ChannelState, DriverName

    if not _admin_actuator_ops_allowed():
        return (
            "Error: actuator_add is disabled. Set "
            "mcp.allow_admin_actuator_ops=true in config.yaml to enable."
        )
    if channels < 1:
        return "Error: channels must be at least 1"
    try:
        driver_name = DriverName(driver)
    except ValueError:
        return f"Error: unknown driver {driver!r}"

    path_err = _validate_actuator_device_path(device_path)
    if path_err is not None:
        return f"Error: {path_err}"

    try:
        probe = get_driver(driver_name, expected_channel_count=channels)
    except NotImplementedError as e:
        return f"Error: {e}"

    enumerated = probe.channel_count()
    if enumerated is not None and enumerated != channels:
        return (
            f"Error: driver enumerated {enumerated} channels but "
            f"channels={channels} disagrees"
        )

    manager = _get_manager()
    actuator = manager.create_actuator(
        name,
        driver_name,
        device_path=device_path or None,
        vid=vid or None,
        pid=pid or None,
        serial_no=serial_no or None,
    )
    for i in range(1, channels + 1):
        manager.add_actuator_channel(actuator.id, i, default_state=ChannelState.OPEN)
    return f"Added actuator {name!r} ({driver}, {channels} channel(s))"


@mcp.tool(annotations=TOOL_ANNOTATIONS["actuator_remove"])
@_with_mcp_activity
def actuator_remove(name: str) -> str:
    """Remove an actuator and any bindings on its channels (PRIVILEGED — gated).

    Requires ``mcp.allow_admin_actuator_ops: true`` in config.yaml.

    Args:
        name: Actuator name.
    """
    if not _admin_actuator_ops_allowed():
        return (
            "Error: actuator_remove is disabled. Set "
            "mcp.allow_admin_actuator_ops=true in config.yaml to enable."
        )
    manager = _get_manager()
    actuator = manager.get_actuator_by_name(name)
    if not actuator:
        return f"Error: actuator '{name}' not found"
    claim_err = _check_bound_claims(
        manager, {c.id for c in actuator.channels}, same_device=False
    )
    if claim_err:
        return claim_err
    manager.delete_actuator(actuator.id)
    return f"Removed actuator {name!r}"


def _check_bound_claims(
    manager,
    channel_ids: set,
    *,
    same_device: bool = True,
    for_sbc: str | None = None,
) -> str | None:
    """Claim-check every SBC bound to one of these actuator channels: a
    relay wired to a claimed board's reset or power is part of that board.
    ``same_device`` also covers other actuator records for the same relay
    board (needed when driving a channel, not when deleting a record)."""
    names = set(manager.sbcs_bound_to_channels(channel_ids, same_device=same_device))
    names.discard(for_sbc)
    return _check_claims_of(manager, names, for_sbc=for_sbc)


@mcp.tool(annotations=TOOL_ANNOTATIONS["actuator_set"])
@_with_mcp_activity
def actuator_set(name: str, channel: int, state: str) -> str:
    """Drive a channel directly, bypassing bindings (PRIVILEGED — gated).

    Requires ``mcp.allow_admin_actuator_ops: true`` in config.yaml.
    Production paths should use `actuate` / `release` / `press` against
    bound channels — those go through verb/shape congruence and
    polarity validation. ``actuator_set`` is only for wiring
    verification.

    Args:
        name: Actuator name.
        channel: Channel index (1-based).
        state: "open" or "closed".
    """
    from labctl.actuators import DriverError, get_driver
    from labctl.core.models import ChannelState

    if not _admin_actuator_ops_allowed():
        return (
            "Error: actuator_set is disabled. Set "
            "mcp.allow_admin_actuator_ops=true in config.yaml to enable."
        )
    try:
        target_state = ChannelState(state)
    except ValueError:
        return f"Error: state must be 'open' or 'closed', got {state!r}"

    manager = _get_manager()
    actuator = manager.get_actuator_by_name(name)
    if not actuator:
        return f"Error: actuator '{name}' not found"
    ch = manager.get_actuator_channel(actuator.id, channel)
    if not ch:
        return f"Error: channel {channel} not on {name!r}"
    claim_err = _check_bound_claims(manager, {ch.id})
    if claim_err:
        return claim_err

    try:
        driver = get_driver(
            actuator.driver, expected_channel_count=len(actuator.channels)
        )
    except NotImplementedError as e:
        return f"Error: {e}"

    from labctl.actuators import Transport

    transport = Transport(
        device_path=actuator.device_path,
        vid=actuator.vid,
        pid=actuator.pid,
        serial_no=actuator.serial_no,
    )
    from labctl.actuators.runtime import _audit_raw_actuator_set, drive_raw

    try:
        outcome = drive_raw(manager, driver, transport, actuator, ch, target_state)
    except DriverError as e:
        return f"Error: {e}"

    if outcome.value != "ok":
        _audit_raw_actuator_set(
            manager,
            actuator,
            ch,
            target_state,
            ok=False,
            error=outcome.value,
        )
        return f"Error: set_channel returned {outcome.value}"
    manager.update_channel_state(ch.id, target_state)
    _audit_raw_actuator_set(manager, actuator, ch, target_state, ok=True)
    return f"Set {name}[{channel}] -> {state}"


@mcp.tool(annotations=TOOL_ANNOTATIONS["bind"])
@_with_mcp_activity
def bind(
    sbc_name: str,
    purpose: str,
    actuator: str,
    channel: int,
    mode: str,
    active_when: str = "closed",
    pulse_ms: Optional[int] = None,
    sample_phase: str = "none",
    notes: str = "",
) -> str:
    """Create a binding linking an actuator channel to (SBC, purpose).

    Args:
        sbc_name: Target SBC.
        purpose: e.g. "recovery_mode", "boot_select", "power_button".
        actuator: Actuator name.
        channel: Channel index (1-based).
        mode: "latch" or "momentary".
        active_when: "closed" or "open" — physical state == "asserted".
        pulse_ms: Required when mode="momentary".
        sample_phase: "pre_power" (set before every power-on) or "none".
            "post_power" is refused: it isn't implemented yet.
        notes: Optional free-text note (wiring photo URL, etc.).
    """
    from labctl.core.models import ChannelState, SamplePhase, ShapeMode

    try:
        shape_mode = ShapeMode(mode)
        shape_active = ChannelState(active_when)
        phase = SamplePhase(sample_phase)
    except ValueError as e:
        return f"Error: {e}"
    # Refused before the claim checks below, which heartbeat the caller's
    # claim; ResourceManager.create_binding refuses it too.
    if phase is SamplePhase.POST_POWER:
        from labctl.core.models import POST_POWER_REFUSED

        return f"Error: {POST_POWER_REFUSED}"

    if shape_mode is ShapeMode.MOMENTARY and pulse_ms is None:
        return "Error: pulse_ms is required when mode='momentary'"
    if shape_mode is ShapeMode.LATCH and pulse_ms is not None:
        return "Error: pulse_ms only applies to momentary bindings"

    manager = _get_manager()
    sbc = manager.get_sbc_by_name(sbc_name)
    if not sbc:
        return f"Error: SBC '{sbc_name}' not found"
    a = manager.get_actuator_by_name(actuator)
    if not a:
        return f"Error: actuator '{actuator}' not found"
    ch = manager.get_actuator_channel(a.id, channel)
    if not ch:
        return f"Error: channel {channel} not on {actuator!r}"
    if ch.default_state == shape_active:
        return (
            f"Error: default_state={ch.default_state.value} and "
            f"active_when={shape_active.value}; the device would always "
            "be asserted. Verify wiring."
        )

    # A channel takes one binding; if a claimed board has it, say so
    # rather than fail on the constraint. Own-board check (heartbeats) last.
    claim_err = _check_bound_claims(manager, {ch.id}, for_sbc=sbc_name) or _check_claim(
        manager, sbc_name, shared=False
    )
    if claim_err:
        return claim_err

    try:
        binding = manager.create_binding(
            sbc.id,
            purpose,
            ch.id,
            shape_mode=shape_mode,
            shape_active=shape_active,
            momentary_pulse_ms=pulse_ms,
            sample_phase=phase,
            notes=notes or None,
        )
    except ValueError as e:  # e.g. post_power, which isn't implemented
        return f"Error: {e}"
    return json.dumps({"bound": _binding_to_dict(binding)})


@mcp.tool(annotations=TOOL_ANNOTATIONS["unbind"])
@_with_mcp_activity
def unbind(sbc_name: str, purpose: str) -> str:
    """Remove a binding.

    Args:
        sbc_name: Target SBC.
        purpose: Binding purpose to remove.
    """
    manager = _get_manager()
    sbc = manager.get_sbc_by_name(sbc_name)
    if not sbc:
        return f"Error: SBC '{sbc_name}' not found"
    claim_err = _check_claim(manager, sbc_name, shared=False)
    if claim_err:
        return claim_err
    binding = manager.get_binding_by_target(sbc.id, purpose)
    if not binding:
        return f"Error: no binding for {sbc_name}:{purpose}"
    manager.delete_binding(binding.id)
    return f"Unbound {sbc_name}:{purpose}"


@mcp.tool(annotations=TOOL_ANNOTATIONS["bindings_list"])
@_with_mcp_activity
def bindings_list(sbc_name: str = "") -> str:
    """List bindings (read-only), optionally filtered by SBC.

    Args:
        sbc_name: Filter to one SBC, or omit for all.
    """
    manager = _get_manager()
    sbc_id = None
    if sbc_name:
        sbc = manager.get_sbc_by_name(sbc_name)
        if not sbc:
            return f"Error: SBC '{sbc_name}' not found"
        sbc_id = sbc.id
    bindings = manager.list_bindings(sbc_id=sbc_id)
    return json.dumps([_binding_to_dict(b) for b in bindings], indent=2)


def _run_binding_verb(sbc_name: str, purpose: str, fn) -> str:
    """Shared error handling for actuate / release / press tools."""
    from labctl.actuators.runtime import (
        ActuationError,
        BindingShapeError,
        ChannelBusyError,
    )

    manager = _get_manager()
    claim_err = _check_claim(manager, sbc_name, mutating=True)
    if claim_err:
        return claim_err
    sbc = manager.get_sbc_by_name(sbc_name)
    if not sbc:
        return f"Error: SBC '{sbc_name}' not found"
    binding = manager.get_binding_by_target(sbc.id, purpose)
    if not binding:
        return f"Error: no binding for {sbc_name}:{purpose}"

    try:
        fn(manager, binding)
    except BindingShapeError as e:
        return f"Error (shape): {e}"
    except ChannelBusyError as e:
        return f"Error (busy): {e}"
    except ActuationError as e:
        return f"Error (actuation): {e}"
    return f"OK: {sbc_name}:{purpose}"


@mcp.tool(annotations=TOOL_ANNOTATIONS["actuate"])
@_with_mcp_activity
def actuate(sbc_name: str, purpose: str) -> str:
    """Drive a latch binding to its active state (sets desired=asserted).

    Args:
        sbc_name: Target SBC.
        purpose: Binding purpose, e.g. "recovery_mode".
    """
    from labctl.actuators.runtime import actuate_binding

    return _run_binding_verb(sbc_name, purpose, actuate_binding)


@mcp.tool(annotations=TOOL_ANNOTATIONS["release"])
@_with_mcp_activity
def release(sbc_name: str, purpose: str) -> str:
    """Drive a latch binding away from active (sets desired=released).

    Args:
        sbc_name: Target SBC.
        purpose: Binding purpose.
    """
    from labctl.actuators.runtime import release_binding

    return _run_binding_verb(sbc_name, purpose, release_binding)


@mcp.tool(annotations=TOOL_ANNOTATIONS["press"])
@_with_mcp_activity
def press(sbc_name: str, purpose: str) -> str:
    """Pulse a momentary binding for its configured pulse_ms.

    Args:
        sbc_name: Target SBC.
        purpose: Binding purpose, e.g. "power_button".
    """
    from labctl.actuators.runtime import press_binding

    return _run_binding_verb(sbc_name, purpose, press_binding)


@mcp.tool(annotations=TOOL_ANNOTATIONS["actuation_status"])
@_with_mcp_activity
def actuation_status(sbc_name: str, purpose: str) -> str:
    """Return desired vs. last state for a binding (read-only).

    Args:
        sbc_name: Target SBC.
        purpose: Binding purpose.
    """
    from labctl.actuators.runtime import binding_status

    manager = _get_manager()
    sbc = manager.get_sbc_by_name(sbc_name)
    if not sbc:
        return f"Error: SBC '{sbc_name}' not found"
    binding = manager.get_binding_by_target(sbc.id, purpose)
    if not binding:
        return f"Error: no binding for {sbc_name}:{purpose}"
    return json.dumps(binding_status(manager, binding), indent=2)


def _run_recovery_composite(sbc_name: str, fn_name: str, fn) -> str:
    from labctl.actuators.runtime import ActuationError, board_cycle_delay
    from labctl.power import PowerController

    manager = _get_manager()
    claim_err = _check_claim(manager, sbc_name, mutating=True)
    if claim_err:
        return claim_err
    sbc = manager.get_sbc_by_name(sbc_name)
    if not sbc:
        return f"Error: SBC '{sbc_name}' not found"
    if not sbc.power_plug:
        return f"Error: no power plug on '{sbc_name}'"

    try:
        delay = board_cycle_delay(manager, sbc)
    except ValueError as e:  # an out-of-range stored delay; nothing touched
        return f"Error: {fn_name} refused: {e}"
    try:
        controller = PowerController.from_plug(sbc.power_plug)
        fn(manager, sbc, controller, delay_s=delay)
    except (ActuationError, RuntimeError) as e:
        return f"Error: {fn_name} failed: {e}"
    return f"OK: {fn_name} {sbc_name} (waited {delay.seconds}s: the {delay.source})"


@mcp.tool(annotations=TOOL_ANNOTATIONS["enter_recovery"])
@_with_mcp_activity
def enter_recovery(sbc_name: str) -> str:
    """Power-aware "enter recovery mode" composite.

    Pre-flight probes the recovery_mode actuator, then power_off →
    sleep → engage strap → power_on. Aborts before any power
    transition if the actuator is unreachable. The sleep is the largest
    stored power-cycle delay among the boards sharing the SBC's plug
    outlet (each counts as 3.0 s if it has none); the result names the
    board it came from.

    Args:
        sbc_name: Target SBC.
    """
    from labctl.actuators.runtime import enter_recovery as _enter

    return _run_recovery_composite(sbc_name, "enter_recovery", _enter)


@mcp.tool(annotations=TOOL_ANNOTATIONS["exit_recovery"])
@_with_mcp_activity
def exit_recovery(sbc_name: str) -> str:
    """Power-aware "leave recovery mode" composite (release strap, normal boot).

    Like enter_recovery: probes the recovery_mode actuator, then
    power_off → sleep → release strap → power_on. The sleep is as for
    enter_recovery: the largest stored delay among the boards on the
    outlet (3.0 s for one with none).

    Args:
        sbc_name: Target SBC.
    """
    from labctl.actuators.runtime import exit_recovery as _exit

    return _run_recovery_composite(sbc_name, "exit_recovery", _exit)


# ---------------------------------------------------------------------------
# Prompts (reusable instruction templates)
# ---------------------------------------------------------------------------


@mcp.prompt()
def debug_sbc(sbc_name: str) -> str:
    """Guide through debugging an unresponsive SBC.

    Args:
        sbc_name: Name of the SBC to debug
    """
    return f"""Debug SBC '{sbc_name}' by following these steps:

1. Check the SBC's current state with the sbc_info tool, sbc_name="{sbc_name}".
2. Check power state with the power_state tool, sbc_name="{sbc_name}".
3. Run a health check using the run_health_check tool with sbc_name="{sbc_name}".

Based on findings:
- If power is OFF: use the power_on tool to turn it on, wait 30 seconds, then re-check health.
- If power is ON but ping fails: the SBC may be hung. Try power_cycle to reboot it.
- If ping succeeds but serial fails: check physical serial cable connections.
- If everything passes but status is wrong: use update_sbc to correct the status.

Report your findings and any actions taken."""  # noqa: E501


@mcp.prompt()
def lab_report() -> str:
    """Generate a comprehensive lab status report."""
    return """Generate a lab status report by:

1. Call lab_status for an overview of all SBCs.
2. Call serial_device_list for registered USB adapters.
3. Call sbc_list for serial port assignments.

Compile a report with:
- Summary: total SBCs, how many online/offline/unknown
- Per-SBC details: name, project, status, IP, power state
- Any issues: SBCs that are offline or in error state
- Serial port utilization: assigned vs unassigned devices
- Recommendations for any problems found"""


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def _release_session_claims():
    """End the claims this MCP process's sessions still hold, at exit.

    The holder never released them, so they end as ``session-lost``, as
    the dead-session sweep ends a dead process's claims: no release
    statement, and the next claimant's custody says the board's state is
    unknown (#84 §2).

    It runs from atexit, so only on an exit that runs it:

    - stdio: when the server exits, i.e. its stdin closes (the client went
      away) or it returns normally. A SIGINT alone doesn't stop it while
      stdin is open (the SDK's stdin reader keeps waiting); SIGTERM ends
      the process without running this, leaving the claims open until
      they expire, as when it is killed.
    - HTTP: on an interactive stop (SIGINT) or a normal exit. A SIGTERM
      stop (systemd, update.sh) never gets here (uvicorn re-raises the
      signal), and that is intended: with authentication, the users'
      claims survive the restart and stay theirs (the user's next session
      holds them by owner, D013), or expire after their heartbeat window
      if the user doesn't come back. Ending every agent's claims on a
      deploy restart would be worse. Without authentication a claim has
      no owner, so after the restart it is nobody's on the new server: it
      refuses its own agent (``sbc_claimed``) until it expires, unless an
      operator frees it with force_release_sbc (every unauthenticated
      caller is one).

    When it does end them, the same user's next session over
    authenticated HTTP is told the claim lapsed (#73); a new stdio process
    is a new identity and is told nothing.

    It runs after the CLI invocation's audit context has ended, so it
    names its own: ``daemon:mcp``, as the claim sweep does. Best effort:
    the database may be gone or locked; the claims then expire after their
    window."""
    with audit.activity_context("daemon:mcp", "daemon"):
        try:
            _get_manager().end_session_claims(_SESSION_ID)
        except Exception:
            logger.debug("Ending session claims at exit failed", exc_info=True)


def _sweep_claims_once() -> None:
    """One pass of the claim sweep: expire stale claims, release dead
    sessions, prune old claims and activity. It runs as ``daemon:mcp``
    (#57): dead-session releases are recorded so; expiries are recorded
    as ``system`` (ResourceManager._record_expired)."""
    from labctl.core import audit

    with audit.activity_context("daemon:mcp", "daemon"):
        config = _get_config()
        counts = _get_manager().sweep_claims(
            config.claims.grace_period_seconds,
            config.claims.auto_prune_released_after_days,
        )
        if any(counts.values()):
            logger.info(
                "Claim sweep: %(expired)d expired, %(dead)d dead-session, "
                "%(pruned)d claims pruned, %(activity_pruned)d activity "
                "events pruned",
                counts,
            )


def _start_expiry_thread(interval: float = 30, record=None):
    """Start a daemon thread that periodically sweeps expired/dead claims,
    and keeps this server's ``record`` (mcp_processes.ServerRecord) there."""
    import threading

    def _sweep_loop():
        while True:
            import time as _t

            _t.sleep(interval)
            try:
                _heartbeat_process_session()
            except Exception:
                logger.debug("Session-claim heartbeat error", exc_info=True)
            try:
                _sweep_claims_once()
            except Exception:
                logger.debug("Claim sweep error", exc_info=True)
            try:
                if record is not None:
                    record.refresh()
            except Exception:
                logger.debug("Server record error", exc_info=True)

    t = threading.Thread(target=_sweep_loop, daemon=True, name="claim-expiry")
    t.start()
    return t


def _warn_unknown_confirm_exemptions(mcp_cfg=None) -> None:
    """Log mcp.confirm_exempt names that aren't tools (likely typos).

    An unknown name fails safe (the intended tool keeps asking for
    confirmation), but silently; say so once at startup. Pass the startup
    config's ``mcp`` section so the warning describes the same file.
    """
    if mcp_cfg is None:
        mcp_cfg = _get_config().mcp
    unknown = sorted(set(mcp_cfg.confirm_exempt) - set(TOOL_ANNOTATIONS))
    if unknown:
        logger.warning(
            "mcp.confirm_exempt lists unknown tool name(s), ignored: %s",
            ", ".join(unknown),
        )


# ---------------------------------------------------------------------------
# HTTP transport security (D012 WS4)
# ---------------------------------------------------------------------------
#
# HTTP clients authenticate with `Authorization: Bearer <api key>`, where the
# keys are the web users' (auth.users[].api_key), whenever auth.enabled is
# true. Without auth the server only listens on loopback. The SDK's bearer
# middleware does the checking and binds each MCP session to the user that
# created it, so one user can't drive another's session by its ID.

_MIN_API_KEY_LENGTH = 16


class McpStartupError(RuntimeError):
    """The MCP server refuses to start with this configuration."""


def _is_loopback(host: str) -> bool:
    """True when ``host`` is a loopback bind address (hostnames: localhost only)."""
    import ipaddress

    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


class _ApiKeyVerifier:
    """SDK token verifier: a bearer token is valid if it is a user's API key.

    Re-reads the startup config file on every request (_fresh_config, not
    the startup snapshot), so removing or rotating a key takes effect
    without a restart; a missing or broken file has no users and fails
    closed, never falling back to another config.
    """

    _config_ok = True
    _reads_started = 0
    _last_reported = 0

    def _report_config_state(self, config, seq: int) -> None:
        """Log when the keys' config file stops (or starts) loading: once
        per change, not per request (requests can be unauthenticated).

        ``seq`` orders the re-reads (they overlap in worker threads): only
        a read newer than the last one reported counts, so a slow read of a
        half-saved file can't log "refusing" after a newer one succeeded.
        Logged whatever log_level says, since it happens only once.
        """
        if seq <= self._last_reported:
            return
        self._last_reported = seq
        ok = not config.load_errors
        if ok == self._config_ok:
            return
        self._config_ok = ok
        with _startup_warnings_visible():
            if ok:
                logger.warning(
                    "API keys: config file loads again (%d user(s) with a key)",
                    len(config.auth.key_users()),
                )
            else:
                logger.warning(
                    "API keys: config not loaded (%s); refusing every key until "
                    "fixed",
                    "; ".join(config.load_errors),
                )

    async def verify_token(self, token: str):
        from mcp.server.auth.provider import AccessToken

        # A fresh load, not _get_config(): while the file is broken there
        # are no users, so every key is refused (fail closed).
        self._reads_started += 1
        seq = self._reads_started
        config = await anyio.to_thread.run_sync(_fresh_config)
        self._report_config_state(config, seq)
        user = config.auth.user_for_api_key(token)
        if user is None:
            return None
        # The role rides in the scopes: _caller_is_operator() reads it.
        return AccessToken(token=token, client_id=user.username, scopes=[user.role])


def _authenticated_user() -> str | None:
    """Username behind the current HTTP request, or None (stdio / no auth)."""
    from mcp.server.auth.middleware.auth_context import get_access_token

    token = get_access_token()
    return token.client_id if token is not None else None


def _header_name_host(entry: str, origin: bool) -> str:
    """The host part of an allowed_hosts ("name[:port]") or
    allowed_origins ("scheme://name[:port]") entry."""
    from urllib.parse import urlsplit

    try:
        return urlsplit(entry if origin else f"//{entry}").hostname or entry
    except ValueError:
        return entry


def _non_loopback_header_names(mcp_cfg) -> list[str]:
    """Configured allowed Host/Origin names that aren't loopback."""
    names = [(e, _header_name_host(e, False)) for e in mcp_cfg.allowed_hosts]
    names += [(e, _header_name_host(e, True)) for e in mcp_cfg.allowed_origins]
    return [entry for entry, name in names if not _is_loopback(name)]


def _http_auth_required(host: str, config) -> bool:
    """Decide whether the HTTP transport requires API keys, or refuse to start.

    Raises McpStartupError for a server reachable beyond loopback without
    authentication (a non-loopback bind, or a loopback bind that accepts a
    non-loopback Host/Origin, i.e. sits behind a proxy), and for
    auth.enabled with no usable API key (nobody could connect).
    """
    if config.auth.enabled:
        keyed = config.auth.key_users()
        for index, user in enumerate(config.auth.users):
            if not user.api_key or user in keyed:
                continue
            # Both fields must be strings; YAML loads unquoted digits as int.
            problems = []
            if not isinstance(user.api_key, str):
                problems.append("api_key is not a string (quote it)")
            if not isinstance(user.username, str) or not user.username:
                problems.append("username is missing or not a string (quote it)")
            logger.warning(
                "auth.users[%d] ignored for API key auth: %s",
                index,
                "; ".join(problems),
            )
        if not keyed:
            raise McpStartupError(
                "auth.enabled is true but no user in auth.users has a usable "
                "api_key (a string, with a string username), so no MCP client "
                "could authenticate. Add one (generate with: labctl user "
                "generate-key); see the warnings above for ignored entries."
            )
        for user in keyed:
            if len(user.api_key) < _MIN_API_KEY_LENGTH:
                logger.warning(
                    "API key for user %r is shorter than %d characters; "
                    "use a long random key",
                    user.username,
                    _MIN_API_KEY_LENGTH,
                )
        return True
    how = (
        "Set auth.enabled: true and give users an api_key (clients then send "
        "'Authorization: Bearer <api_key>')"
    )
    if not _is_loopback(host):
        raise McpStartupError(
            f"Refusing to serve MCP over HTTP on {host} without authentication. "
            f"{how}, or bind to 127.0.0.1."
        )
    exposed = _non_loopback_header_names(config.mcp)
    if exposed:
        raise McpStartupError(
            "Refusing to serve MCP over HTTP without authentication while "
            f"mcp.allowed_hosts/allowed_origins accept {', '.join(exposed)}: "
            "a proxy would expose every tool unauthenticated. "
            f"{how}, or remove those entries."
        )
    return False


def _transport_security(host: str, mcp_cfg):
    """Host/Origin header checks (DNS-rebinding protection) for HTTP.

    Loopback binds always accept the loopback names, plus any configured
    ``mcp.allowed_hosts`` / ``allowed_origins`` (e.g. a reverse proxy's
    public name). A non-loopback bind is checked only when hosts are
    configured: its reachable names can't be guessed, and API-key auth is
    mandatory there anyway.
    """
    from mcp.server.transport_security import TransportSecuritySettings

    hosts = list(mcp_cfg.allowed_hosts)
    origins = list(mcp_cfg.allowed_origins)
    if _is_loopback(host):
        bind = f"[{host.strip('[]')}]" if ":" in host else host
        for name in dict.fromkeys(["127.0.0.1", "localhost", "[::1]", bind]):
            hosts.append(f"{name}:*")
            origins.append(f"http://{name}:*")
            origins.append(f"https://{name}:*")
    if not hosts:
        logger.warning(
            "mcp.allowed_hosts is not set: Host headers are not checked on %s "
            "(API keys are still required)%s",
            host,
            (
                "; mcp.allowed_origins is ignored without allowed_hosts"
                if origins
                else ""
            ),
        )
        return None
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=list(dict.fromkeys(hosts)),
        allowed_origins=list(dict.fromkeys(origins)),
    )


def _enable_http_auth() -> None:
    """Make the HTTP app require bearer tokens checked by _ApiKeyVerifier.

    The SDK only takes a token verifier in the MCPServer constructor, but
    `mcp` is built at import (the tool decorators need it) before we know
    the transport, so set the two attributes streamable_http_app() reads.
    test_mcp_server pins this against the SDK with real HTTP requests.
    """
    from mcp.server.auth.settings import AuthSettings

    # issuer_url is mandatory but unused: with no OAuth provider and no
    # resource_server_url the SDK neither serves nor advertises it.
    mcp.settings.auth = AuthSettings(
        issuer_url="http://localhost", resource_server_url=None
    )
    mcp._token_verifier = _ApiKeyVerifier()


@contextmanager
def _startup_warnings_visible():
    """Let startup warnings through even if the config's log_level is
    quieter (e.g. ERROR): they're the misconfigurations an operator needs
    to see in the journal or in `labctl mcp --check`."""
    root = logging.getLogger()
    saved = root.level
    if root.getEffectiveLevel() > logging.WARNING:
        root.setLevel(logging.WARNING)
    try:
        yield
    finally:
        root.setLevel(saved)


def _warn_config_load_errors(config) -> None:
    for error in config.load_errors:
        logger.warning("Config file not loaded, ignored: %s", error)


def check_stdio_startup(config) -> None:
    """The stdio transport's startup checks (warnings only).

    run_server(transport="stdio") runs this before serving, and
    `labctl mcp --check` runs it alone.
    """
    with _startup_warnings_visible():
        _warn_config_load_errors(config)
        _warn_unknown_confirm_exemptions(config.mcp)


def http_tls_files(config, cert: str | None = None, key: str | None = None):
    """The ``(cert_file, key_file)`` to serve HTTP with TLS, or None.

    ``--cert``/``--key`` take precedence over mcp.cert_file/key_file; both
    or neither must be given, and both must be readable files. Raises
    McpStartupError otherwise, before anything is served.
    """
    cert = cert or config.mcp.cert_file or None
    key = key or config.mcp.key_file or None
    if not cert and not key:
        return None
    if not (cert and key):
        raise McpStartupError(
            "TLS needs both a certificate and a key (--cert/--key or "
            "mcp.cert_file/mcp.key_file); only one was given"
        )
    import ssl

    for label, path in (("certificate", cert), ("key", key)):
        try:
            with open(path, "rb"):
                pass
        except OSError as e:
            raise McpStartupError(
                f"TLS {label} {path} can't be read: {e.strerror or e}"
            ) from e
    try:
        # What uvicorn will do, now, so a bad file fails the start (and
        # --check) instead of crashing after "TLS with certificate".
        ssl.create_default_context(ssl.Purpose.CLIENT_AUTH).load_cert_chain(cert, key)
    except (ssl.SSLError, ValueError) as e:
        raise McpStartupError(
            f"TLS certificate {cert} and key {key} don't load as a pair: {e}"
        ) from e
    return cert, key


def _warn_upload_settings(mcp_cfg) -> None:
    """Uploads that tools couldn't use, or that can't be stored."""
    upload_dir = mcp_cfg.upload_dir
    if not upload_dir:
        return
    resolved = os.path.realpath(upload_dir)
    if not os.path.isdir(resolved):
        logger.warning(
            "mcp.upload_dir %s is not a directory: uploads will fail", upload_dir
        )
    roots = [os.path.realpath(r) for r in mcp_cfg.allowed_read_paths]
    if not any(os.path.commonpath([resolved, r]) == r for r in roots):
        logger.warning(
            "mcp.upload_dir %s is outside mcp.allowed_read_paths: tools can't "
            "read what is uploaded there",
            upload_dir,
        )


def check_http_startup(host: str, config, tls=None):
    """The HTTP transport's startup checks, without serving anything.

    run_server(transport="http") runs exactly this before serving, and
    `labctl mcp --http PORT --check` runs it alone. Returns
    ``(auth_required, transport_security)``; raises McpStartupError when
    the server would refuse to start, including when a config file it
    should read can't be loaded: falling back to another file or to
    built-in defaults could mean serving without the authentication the
    intended config enables. Logs the startup warnings (running without
    auth, short keys, ignored users, unchecked Host headers, unknown
    confirm exemptions) whatever the configured log_level.
    """
    if config.load_errors:
        raise McpStartupError(
            "Refusing to serve MCP over HTTP: config not loaded ("
            + "; ".join(config.load_errors)
            + "). Serving on another file or on built-in defaults could "
            "drop the authentication the intended config enables."
        )
    with _startup_warnings_visible():
        required = _http_auth_required(host, config)
        if not required:
            logger.warning(
                "MCP HTTP on %s without authentication (auth.enabled is false); "
                "any local user can call tools. Do not put a reverse proxy in "
                "front without enabling auth: one that forwards Host as "
                "127.0.0.1 can't be detected and would expose every tool",
                host,
            )
        security = _transport_security(host, config.mcp)
        _warn_unknown_confirm_exemptions(config.mcp)
        _warn_upload_settings(config.mcp)
        if required and tls is None and not _is_loopback(host):
            logger.warning(
                "MCP HTTP on %s without TLS: API keys and uploads cross the "
                "network unencrypted. Use --cert/--key (mcp.cert_file/key_file), "
                "a TLS proxy, or an SSH tunnel",
                host,
            )
    return required, security


def run_server(
    transport: str = "stdio",
    http_port: int = 8080,
    host: str = "127.0.0.1",
    cert: str | None = None,
    key: str | None = None,
):
    """Start the MCP server.

    Args:
        transport: "stdio" or "http" (streamable HTTP).
        http_port: TCP port for the HTTP transport.
        host: Bind address for the HTTP transport. Defaults to loopback;
            any other address requires auth.enabled with API keys.
        cert, key: TLS certificate and key files for the HTTP transport
            (default: mcp.cert_file / mcp.key_file; none means plain HTTP).

    Raises:
        McpStartupError: the HTTP settings are unsafe or unusable.
    """
    import atexit

    if transport not in ("stdio", "http"):
        raise ValueError(f"Unknown transport: {transport}")
    _set_transport(transport)

    global _http_security, _http_tls, _PARENT_PID

    security = tls = None
    config = _get_config()
    if transport == "http":
        tls = http_tls_files(config, cert, key)
        required, security = check_http_startup(host, config, tls)
        # On stdout (not the protocol channel over HTTP), whatever log_level
        # says: the service journal shows the auth mode of every start.
        # scripts/update.sh greps these exact strings; keep them in sync.
        print(
            (
                "MCP HTTP: API keys required"
                if required
                else "MCP HTTP: no authentication (loopback only)"
            ),
            flush=True,
        )
        if tls:
            print(f"MCP HTTP: TLS with certificate {tls[0]}", flush=True)
        if required:
            _enable_http_auth()
        _http_security = security
        _http_tls = bool(tls)
    else:
        check_stdio_startup(config)
        _PARENT_PID = os.getppid()
    # From here on, every load_config() in this process (tools, database,
    # allowlists, confirmation, actuator gate, Kasa, health, the claim
    # sweep) gets this config: edits take effect on restart (update.sh
    # restarts). Only API keys are re-read, from this same file, per
    # request (_ApiKeyVerifier), so revoking a key needs no restart.
    from labctl.core.config import snapshot_config

    snapshot_config(config)

    atexit.register(_release_session_claims)
    # For `labctl mcp ps` (#138). Killed, the server leaves it behind; the
    # next one to start removes it.
    record = mcp_processes.ServerRecord(transport, _SESSION_ID)
    atexit.register(record.remove)
    _start_expiry_thread(interval=30, record=record)

    with _exit_signals(transport):
        try:
            if transport == "stdio":
                mcp.run(transport="stdio")
            else:
                _serve_http(host, http_port, security, tls)
        finally:
            # Not at atexit, when a cycle in progress couldn't start threads. An
            # HTTP server stopped by a signal never gets here: _http_server.
            _end_boot_tests()


def _http_server(host: str, port: int, security, tls):
    """The uvicorn server for the streamable-HTTP app (with the upload
    route), with TLS when ``tls`` is ``(cert_file, key_file)``. The SDK's
    own runner takes no TLS options; this is the same app and server
    config otherwise."""
    import uvicorn

    # A session with no request in flight for this long is dropped by the
    # SDK, and its client has to connect again (#134).
    idle_minutes = _get_config().mcp.http_session_idle_minutes
    app = mcp.streamable_http_app(
        transport_security=security,
        host=host,
        session_idle_timeout=idle_minutes * 60,
    )
    # On a signal uvicorn shuts the app down and then lets the signal kill
    # the process: a power cycle in progress is waited for here (D030).
    app_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(app):
        async with app_lifespan(app) as state:
            yield state
        await anyio.to_thread.run_sync(_end_boot_tests)

    app.router.lifespan_context = lifespan

    ssl = {"ssl_certfile": tls[0], "ssl_keyfile": tls[1]} if tls else {}
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host=host,
            port=port,
            log_level=mcp.settings.log_level.lower(),
            **ssl,
        )
    )
    from labctl.sdwire import writer

    handle_exit = server.handle_exit

    def on_signal(sig, frame) -> None:
        # Before it waits for the open requests. A flash would keep it
        # waiting past systemd's patience: it is stopped, and says so.
        _stop_boot_tests()
        if writer.stopping is None:
            writer.stopping = _SERVER_EXITING
            threading.Thread(
                target=_exit_after_grace, daemon=True, name="exit-grace"
            ).start()
        handle_exit(sig, frame)

    server.handle_exit = on_signal
    return server


# How long the HTTP server waits for a port that is in use before giving
# up. Seen once on a deploy: the new server's bind failed ~1 s after the
# old one had exited (what held the port is unknown), and systemd only
# restarted it after RestartSec. ("MCP server:" messages: update.sh reads
# "MCP HTTP:" lines as the auth mode.)
BIND_RETRY_SECONDS = 15.0


def _bind_sockets(
    host: str,
    port: int,
    *,
    retry_seconds: float = BIND_RETRY_SECONDS,
    sleep=_time_mod.sleep,
    clock=_time_mod.monotonic,
) -> list:
    """Sockets bound to ``host``:``port``, made as asyncio's
    create_server (what uvicorn uses for a host and port) makes them: one
    per getaddrinfo address ("" for all interfaces), SO_REUSEADDR,
    IPV6_V6ONLY on IPv6, skipping an address whose family this host can't
    create or bind (EADDRNOTAVAIL, e.g. IPv6 disabled; Python 3.12's
    asyncio skips it too, 3.10's doesn't, and uvicorn then reports that
    error itself). While an address is
    in use, closes them and tries again, for up to ``retry_seconds``; other
    errors, an address still in use at the end, or no address at all, are
    raised."""
    import socket

    infos = {
        (family, socktype, proto, addr)
        for family, socktype, proto, _, addr in socket.getaddrinfo(
            host or None, port, type=socket.SOCK_STREAM, flags=socket.AI_PASSIVE
        )
    }
    deadline = clock() + retry_seconds
    announced = False
    while True:
        sockets = []
        try:
            for family, socktype, proto, addr in sorted(infos, key=repr):
                try:
                    sock = socket.socket(family, socktype, proto)
                except OSError:
                    continue  # a family/type this host doesn't support
                try:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    if family == socket.AF_INET6:
                        sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
                    sock.bind(addr)
                except OSError as e:
                    sock.close()
                    if e.errno == errno.EADDRNOTAVAIL:
                        continue  # the family isn't enabled here
                    raise
                sockets.append(sock)
            if not sockets:
                raise OSError(f"could not bind on any address of {host or '*'}:{port}")
            return sockets
        except OSError as e:
            for sock in sockets:
                sock.close()
            if e.errno != errno.EADDRINUSE or clock() >= deadline:
                raise
            if not announced:
                print(
                    f"MCP server: {host}:{port} is in use; retrying for up to "
                    f"{retry_seconds:g}s",
                    flush=True,
                )
                announced = True
            sleep(0.5)


def _wait_for_port(host: str, port: int) -> None:
    """Return once ``host``:``port`` can be bound, as uvicorn will bind it
    (waiting up to BIND_RETRY_SECONDS while it is in use); exit 1 if it
    can't. The probe sockets are closed again (never listening, so nothing
    mistakes them for the server): uvicorn binds its own."""
    try:
        sockets = _bind_sockets(host, port)
    except OSError as e:
        print(f"MCP server: can't listen on {host}:{port}: {e}", file=sys.stderr)
        sys.exit(1)
    for sock in sockets:
        sock.close()


def _serve_http(host: str, port: int, security, tls) -> None:
    # The app first, so uvicorn binds right after the wait.
    server = _http_server(host, port, security, tls)
    _wait_for_port(host, port)
    server.run()


if __name__ == "__main__":
    run_server()
