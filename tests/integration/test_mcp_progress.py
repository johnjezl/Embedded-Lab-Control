"""Long MCP calls report progress, so that a client doesn't drop them as
idle (#134)."""

import re
import threading
from contextlib import contextmanager
from unittest.mock import patch

import anyio
import pytest
from mcp import Client

from labctl import mcp_server


@pytest.fixture(autouse=True)
def fast():
    with patch.object(mcp_server, "PROGRESS_INTERVAL_SECONDS", 0.02):
        yield


@contextmanager
def _tool(fn):
    """``fn`` registered on the labctl server for the test."""
    mcp_server.mcp.add_tool(fn)
    try:
        yield
    finally:
        mcp_server.mcp.remove_tool(fn.__name__)


def _call(name, on_progress=None):
    """Call the tool as a client; ``on_progress(progress, message)``."""

    async def heard(progress, total, message):
        on_progress(progress, message)

    async def main():
        with anyio.fail_after(20):
            async with Client(mcp_server.mcp) as client:
                return await client.call_tool(
                    name, {}, progress_callback=heard if on_progress else None
                )

    return anyio.run(main)


def test_a_silent_tool_reports_progress_until_it_ends():
    heard = []
    enough = threading.Event()

    def slow_probe() -> str:
        assert enough.wait(10)
        return "done"

    def on_progress(progress, message):
        heard.append((progress, message))
        if len(heard) == 3:
            enough.set()

    with _tool(slow_probe):
        result = _call("slow_probe", on_progress)
    assert result.content[0].text == "done"
    values = [p for p, _ in heard]
    assert values == sorted(values)
    assert re.fullmatch(r"slow_probe: running \(\d+ s\)", heard[0][1])


def test_the_tool_says_what_it_is_doing():
    told = threading.Event()

    def noting_probe() -> str:
        mcp_server._note_progress("4 of 15 runs done")
        assert told.wait(10)
        return "done"

    def on_progress(_, message):
        if "4 of 15 runs done" in message:
            told.set()

    with _tool(noting_probe):
        _call("noting_probe", on_progress)
    assert told.is_set()


def test_waiting_for_the_hardware_lock_is_reported():
    """A call queued behind another board's long call isn't silent."""
    waited = threading.Event()

    def queued_probe() -> str:
        with mcp_server._noting_the_wait(lock):
            return "done"

    lock = threading.Lock()
    lock.acquire()

    def on_progress(_, message):
        if "waiting for another labctl call" in message and not waited.is_set():
            waited.set()
            lock.release()

    with _tool(queued_probe):
        result = _call("queued_probe", on_progress)
    assert waited.is_set()
    assert result.content[0].text == "done"


def test_hardware_tools_note_the_wait():
    """Every tool that takes the hardware lock takes it that way."""
    seen = []

    @contextmanager
    def noting(lock):
        seen.append(lock)
        yield

    def probe():
        return "ok"

    with (
        patch.object(mcp_server, "_noting_the_wait", noting),
        patch.object(mcp_server, "_with_confirmation", lambda f: f),
        patch.object(mcp_server, "_heartbeat_caller_session_claims"),
    ):
        assert mcp_server._with_mcp_activity(probe)() == "ok"
    assert seen == [mcp_server._HARDWARE_LOCK]


def test_a_client_that_asks_for_no_progress_is_unaffected():
    def quiet_probe() -> str:
        threading.Event().wait(0.1)
        return "done"

    with _tool(quiet_probe):
        assert _call("quiet_probe").content[0].text == "done"


class _Context:
    """A request whose client can't take progress."""

    def __init__(self, error=None):
        self.calls = 0
        self.error = error

    async def report_progress(self, *_):
        self.calls += 1
        if self.error:
            raise self.error


def test_failed_progress_does_not_end_the_call():
    context = _Context(anyio.ClosedResourceError())

    async def main():
        with anyio.move_on_after(0.5) as scope:
            await mcp_server._send_progress(
                context, "probe", mcp_server._ProgressNote()
            )
        return scope.cancelled_caught

    assert anyio.run(main) is False  # it returned by itself
    assert context.calls == 1


def test_a_tool_error_is_not_wrapped():
    """The caller gets the tool's own error, not an ExceptionGroup."""
    from mcp.server.mcpserver.exceptions import ToolError

    def failing_probe() -> str:
        raise ToolError("no such thing")

    with _tool(failing_probe):
        with pytest.raises(ToolError, match="no such thing"):
            anyio.run(mcp_server.mcp.call_tool, "failing_probe", {}, _Context())
        result = _call("failing_probe")
    assert result.is_error
    assert "no such thing" in result.content[0].text


def test_boot_test_reports_its_runs():
    from labctl.serial.boot_test import BootRunResult

    note = mcp_server._ProgressNote()
    token = mcp_server._PROGRESS_NOTE.set(note)
    try:
        mcp_server._note_boot_run(4, 15, BootRunResult(4, True, 131.0, True))
        assert note.text == "4 of 15 runs done, the last one PASS (131.0 s)"
        mcp_server._note_boot_run(5, 15, BootRunResult(5, False, 300.0, False))
        assert "FAIL" in note.text
    finally:
        mcp_server._PROGRESS_NOTE.reset(token)
