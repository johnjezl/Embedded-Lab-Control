"""
Serial port capture and send utilities.

Provides functions to capture serial output and send data via ser2net TCP
connections. Used by CLI commands and MCP tools.
"""

import logging
import re
import select
import socket
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional, Union

from labctl.serial.console import (
    ConsoleError,
    ConsoleReader,
    Subscription,
    close_console,
    connect,
    shared_console,
)

logger = logging.getLogger(__name__)


@dataclass
class CaptureResult:
    """Result of a serial capture operation.

    ``elapsed_seconds`` runs to the pattern match when there was one; the
    moment spent finishing the matched line after it isn't counted (a boot
    test reports it as the boot time).
    """

    output: str = ""
    lines: int = 0
    pattern_matched: bool = False
    elapsed_seconds: float = 0.0
    # Times the console connection was lost and made again meanwhile.
    gaps: int = 0

    def to_mcp_string(self, pattern: Optional[str] = None) -> str:
        """Format as MCP tool return string."""
        if not self.pattern_matched:
            status = "timeout"
        elif pattern:
            status = f"pattern '{pattern}' matched"
        else:  # the caller didn't say which
            status = "pattern matched"
        header = (
            f"[Captured {self.lines} lines in {self.elapsed_seconds:.1f}s, "
            f"{status}]"
        )
        if self.gaps:
            header += (
                f"\n[The console connection was lost {self.gaps} time(s) "
                "meanwhile: output may be missing]"
            )
        return f"{header}\n{self.output}"


@dataclass
class SendResult:
    """Result of a serial send operation."""

    sent: bool = False
    bytes_sent: int = 0
    capture: Optional[CaptureResult] = None

    def to_mcp_string(self, pattern: Optional[str] = None) -> str:
        """Format as MCP tool return string (``pattern``: the regex the
        capture was to stop on)."""
        if self.capture:
            return self.capture.to_mcp_string(pattern=pattern)
        return f"Sent {self.bytes_sent} bytes"


@dataclass
class SendPacing:
    """Outbound write pacing to avoid receiver UART RX-FIFO overrun.

    A gapless burst gives the receiver's RX ISR no window to drain its
    FIFO, so a sustained write can lose a contiguous mid-payload byte
    window. Writing ``chunk_size`` bytes per slice with ``delay_ms``
    between slices inserts the gaps the receiver needs. ``chunk_size=1``
    expresses per-byte pacing.

    The wire still transmits at the configured baud rate; pacing only
    controls how the payload is fed to ser2net, which is what creates
    the inter-slice gaps on the UART.
    """

    chunk_size: int = 0
    delay_ms: float = 0.0

    @property
    def enabled(self) -> bool:
        return self.chunk_size > 0 and self.delay_ms > 0


# Pause between the parts of a multi-part send (one per named key). Meant
# to let consoles that time out a lone ESC quickly (e.g. U-Boot's menus)
# see it as a key; not checked on hardware, and firmware that waits longer
# for the rest of a sequence (EDK2 waits up to ~2 s) is not helped by it.
PART_GAP_SECONDS = 0.05


def _write_payload(
    sock: socket.socket,
    raw: Union[bytes, list[bytes]],
    pacing: Optional[SendPacing] = None,
) -> None:
    """Write ``raw`` to ``sock``, optionally paced into delayed slices.

    A list is written part by part with PART_GAP_SECONDS between parts.
    """
    if isinstance(raw, list):
        for i, part in enumerate(raw):
            if i:
                time.sleep(PART_GAP_SECONDS)
            _write_payload(sock, part, pacing)
        return
    if pacing is None or not pacing.enabled:
        sock.sendall(raw)
        return
    delay = pacing.delay_ms / 1000.0
    step = pacing.chunk_size
    for i in range(0, len(raw), step):
        sock.sendall(raw[i : i + step])
        if i + step < len(raw):
            time.sleep(delay)


def _payload_len(raw: Union[bytes, list[bytes]]) -> int:
    return sum(map(len, raw)) if isinstance(raw, list) else len(raw)


def resolve_port(manager, port_name: str):
    """Resolve a port name to a SerialPort object.

    Tries alias first, then falls back to SBC name + console port.

    Args:
        manager: ResourceManager instance
        port_name: Port alias or SBC name

    Returns:
        SerialPort object

    Raises:
        ValueError: If port cannot be resolved
    """
    # Try alias first
    port = manager.get_serial_port_by_alias(port_name)
    if port:
        return port

    # Fall back to SBC name -> console port
    sbc = manager.get_sbc_by_name(port_name)
    if sbc:
        if sbc.console_port:
            return sbc.console_port
        raise ValueError(f"SBC '{port_name}' has no console port assigned")

    raise ValueError(f"'{port_name}' is not a known port alias or SBC name")


def port_moved(manager, port, *, strict: bool = False) -> Optional[str]:
    """Why a long call on ``port`` must end: it was removed or given to
    another board meanwhile, and its TCP number with it. When that can't
    be read, the call may go on (None), or with ``strict`` the error is
    raised."""
    try:
        now = manager.get_serial_port(port.sbc_id, port.port_type)
    except Exception:  # a busy database: ask again next time
        if strict:
            raise
        logger.debug("Reading serial port %s failed", port.id, exc_info=True)
        return None
    if now is None or (now.tcp_port, now.device_path) != (
        port.tcp_port,
        port.device_path,
    ):
        return "the serial port was removed or reassigned"
    return None


def check_board(manager, sbc_id: int, check: Callable[[str], Any]) -> Any:
    """``check(name)`` for the board with this ID, by the name it has: made
    again if it is renamed meanwhile, since a check of a name that is gone
    finds nothing. None if there is no such board."""
    for _ in range(5):
        board = manager.get_sbc(sbc_id)
        if board is None:
            return None
        result = check(board.name)
        now = manager.get_sbc(sbc_id)
        if result or now is None or now.name == board.name:
            return result
    raise RuntimeError(f"board {sbc_id} is being renamed again and again")


def port_target(manager, port):
    """The activity-stream target for a serial port: its SBC, or the port
    itself if it has none (#57). Its sharers are the boards with a port on
    the same serial device: a write reaches them too."""
    from types import SimpleNamespace

    from labctl.core.audit import Target

    def sharers() -> list:
        return manager.sbcs_sharing(
            serial_device_path=port.device_path,
            serial_device_id=getattr(port, "serial_device_id", None),
            tcp_port=getattr(port, "tcp_port", None),
        )

    sbc = manager.get_sbc(port.sbc_id) if port.sbc_id else None
    name = port.alias or port.device_path
    if sbc is not None:
        return Target(manager.db, sbc, sharers=sharers, port=name)
    return Target(
        manager.db,
        SimpleNamespace(id=port.id, name=name),
        "serial_port",
        sharers=sharers,
    )


# How long a capture goes on after its pattern matched on a line that hasn't
# ended yet, to get the rest of the line. The rest of a line being printed
# follows at once (0.3 s is over 3000 characters at 115200 baud, 288 at
# 9600), also when USB or ser2net delivers it in pieces; a prompt never gets
# its newline, so this is also what a match on a prompt costs.
LINE_GRACE_SECONDS = 0.3


# How long a capture on a shared console waits for its connection, when that
# is down (a USB console that comes up with its board).
CONSOLE_WAIT_SECONDS = 10.0

# A connection of our own, or this process's shared reader (#133).
_Source = Union[socket.socket, Subscription]


def _recv_within(sock: _Source, seconds: float) -> Optional[bytes]:
    """Data from the non-blocking ``sock`` within ``seconds``: None if
    there was none, ``b""`` if the connection was closed."""
    if isinstance(sock, Subscription):
        return sock.recv_within(seconds)
    readable, _, _ = select.select([sock], [], [], seconds)
    if not readable:
        return None
    try:
        return sock.recv(4096)
    except BlockingIOError:
        return None


def _finish_line(sock: _Source, buffer: bytes, deadline: float) -> bytes:
    """``buffer``, the start of a line, with the rest of the line: up to
    its newline, or what came by ``deadline``. Anything after the newline
    is dropped, as if it hadn't been read."""
    while b"\n" not in buffer:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            data = _recv_within(sock, remaining)
        except OSError:
            break  # the match stands: don't lose it to a dropped connection
        if data is None:
            continue
        if not data:
            break
        buffer += data
    return buffer.split(b"\n", 1)[0]


def _read_lines(
    sock: _Source,
    start_time: float,
    timeout: float,
    until_pattern: Optional[re.Pattern] = None,
) -> tuple[list[str], Optional[int], float]:
    """Read lines from the non-blocking ``sock`` until ``until_pattern``
    matches one, ``timeout`` seconds after ``start_time`` (a
    ``time.monotonic()``), or the connection closes.

    The pattern is also tried on a line that hasn't ended yet, since a
    prompt has no newline. The output then still ends with a whole line:
    reading goes on to the newline, for LINE_GRACE_SECONDS at most and
    never past the timeout. What arrived together with the match is kept.

    Returns the lines, the index of the first one that matched (None
    without a match), and the seconds from ``start_time`` to the match (or
    to the end, without one).
    """
    lines: list[str] = []
    matched: Optional[int] = None
    buffer = b""
    deadline = start_time + timeout

    while matched is None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        data = _recv_within(sock, min(remaining, 0.5))
        if data is None:
            continue
        if not data:
            break  # Connection closed

        buffer += data
        *complete, buffer = buffer.split(b"\n")
        for raw in complete:
            line = raw.decode("utf-8", errors="replace").rstrip()
            lines.append(line)
            if matched is None and until_pattern and until_pattern.search(line):
                matched = len(lines) - 1

        # Check partial buffer for pattern (e.g. prompts without newline)
        if until_pattern and buffer and matched is None:
            partial = buffer.decode("utf-8", errors="replace")
            if until_pattern.search(partial):
                matched = len(lines)  # it is added below

    now = time.monotonic()
    if matched is not None and buffer:
        buffer = _finish_line(sock, buffer, min(deadline, now + LINE_GRACE_SECONDS))

    # The last line, when it has no newline
    last = buffer.decode("utf-8", errors="replace").rstrip()
    if last:
        lines.append(last)
        if matched is None and until_pattern and until_pattern.search(last):
            matched = len(lines) - 1

    return lines, matched, now - start_time


def capture_serial_output(
    tcp_host: str,
    tcp_port: int,
    timeout: float = 15.0,
    until_pattern: Optional[str] = None,
    tail: Optional[int] = None,
    console: Optional[Subscription] = None,
) -> CaptureResult:
    """Capture serial output from a ser2net TCP port.

    Connects to the ser2net TCP port, reads output until timeout or
    pattern match, then disconnects. If this process is already reading
    the port (a capture to a file, #133), it shares that connection.

    Args:
        tcp_host: Host where ser2net is running (usually "localhost")
        tcp_port: TCP port for the serial connection
        timeout: Maximum seconds to capture
        until_pattern: Regex pattern to stop on (matched per line). A
            match on a line still being printed waits briefly for the rest
            of it (LINE_GRACE_SECONDS, within the timeout)
        tail: Return only last N lines (None = all); more if needed to
            include the line that matched, when others arrived with it
        console: Read from this subscription, with what it already holds,
            instead of connecting (boot tests)

    Returns:
        CaptureResult with captured output and metadata.

    Raises:
        ValueError: If ``tail`` is negative
        RuntimeError: If the connection fails
    """
    if tail is not None and tail < 0:
        raise ValueError(f"tail can't be negative (got {tail})")

    compiled_pattern = None
    if until_pattern:
        compiled_pattern = re.compile(until_pattern)

    start_time = time.monotonic()
    gaps = 0
    shared = None
    # A boot test's console may come up with its board, at any time
    wait = timeout
    if console is None:
        wait = min(timeout, CONSOLE_WAIT_SECONDS)
        shared = shared_console(tcp_host, tcp_port)
        if shared is not None:
            console = shared.subscribe()

    if console is not None:
        try:
            if not console.pending:  # else read that, console or not
                _await_console(console.reader, wait)
            captured_lines, matched, elapsed = _read_lines(
                console, start_time, timeout, compiled_pattern
            )
            gaps = console.gaps
        finally:
            if shared is not None:
                shared.remove(console)
                close_console(shared)
    else:
        captured_lines, matched, elapsed = _capture_directly(
            tcp_host, tcp_port, start_time, timeout, compiled_pattern
        )

    if tail and len(captured_lines) > tail:
        first = len(captured_lines) - tail
        if matched is not None:
            first = min(first, matched)
        output_lines = captured_lines[first:]
    else:
        output_lines = captured_lines

    return CaptureResult(
        output="\n".join(output_lines),
        lines=len(output_lines),
        pattern_matched=matched is not None,
        elapsed_seconds=round(elapsed, 1),
        gaps=gaps,
    )


def _await_console(reader: ConsoleReader, seconds: float) -> None:
    if not reader.wait_connected(seconds):
        raise ConsoleError(reader.last_error or "The console is not connected")


def _capture_directly(
    tcp_host: str,
    tcp_port: int,
    start_time: float,
    timeout: float,
    pattern: Optional[re.Pattern],
) -> tuple[list[str], Optional[int], float]:
    """:func:`_read_lines` on a connection of its own."""
    sock = connect(tcp_host, tcp_port)
    try:
        sock.setblocking(False)
        return _read_lines(sock, start_time, timeout, pattern)
    except (ConnectionRefusedError, OSError) as e:
        raise RuntimeError(
            f"Cannot connect to serial port at {tcp_host}:{tcp_port}: {e}"
        )
    finally:
        try:
            sock.close()
        except Exception:
            pass


def send_serial_data(
    tcp_host: str,
    tcp_port: int,
    data: Union[str, list[bytes]],
    newline: bool = True,
    capture_timeout: Optional[float] = None,
    capture_until: Optional[str] = None,
    pacing: Optional[SendPacing] = None,
    *,
    target=None,
) -> SendResult:
    """:func:`_send_serial_data`, recorded as ``serial_send`` against
    ``target`` (:func:`port_target`) when given, and on the boards sharing
    the serial device once the data is written. Only the size is recorded,
    never the data (it can be a password typed at a login prompt)."""

    def run(touching: Optional[Callable[[], None]] = None) -> Any:
        return _send_serial_data(
            tcp_host,
            tcp_port,
            data,
            newline,
            capture_timeout,
            capture_until,
            pacing,
            touching=touching,
        )

    if target is None:
        return run()
    return target.run_shared(
        "serial_send",
        run,
        summary=lambda r: {"bytes_sent": r.bytes_sent},
    )


def _send_serial_data(
    tcp_host: str,
    tcp_port: int,
    data: Union[str, list[bytes]],
    newline: bool = True,
    capture_timeout: Optional[float] = None,
    capture_until: Optional[str] = None,
    pacing: Optional[SendPacing] = None,
    touching=None,
) -> SendResult:
    """Send data to a serial port via ser2net TCP.

    Optionally captures the response after sending.

    Args:
        tcp_host: Host where ser2net is running
        tcp_port: TCP port for the serial connection
        data: Text to send (UTF-8), or a list of byte parts written with
            a short pause between them
        newline: Append \\r\\n after data (default True)
        capture_timeout: If set, capture response for this many seconds
        capture_until: If set, capture until this regex matches
        pacing: Optional write pacing to avoid receiver RX-FIFO overrun
        touching: Called once connected, just before the data is written

    Returns:
        SendResult with send status and optional capture.
    """
    if isinstance(data, list):
        raw = list(data)
        if newline:
            raw.append(b"\r\n")
    else:
        raw = data.encode("utf-8")
        if newline:
            raw += b"\r\n"

    shared = shared_console(tcp_host, tcp_port)
    if shared is not None:
        try:
            return _send_shared(
                shared, raw, capture_timeout, capture_until, pacing, touching
            )
        finally:
            close_console(shared)

    if capture_timeout is not None:
        # Send and capture in one connection
        return _send_and_capture(
            tcp_host,
            tcp_port,
            raw,
            capture_timeout,
            capture_until,
            pacing,
            touching,
        )

    # Send only
    sock = connect(tcp_host, tcp_port)
    try:
        if touching is not None:
            touching()
        _write_payload(sock, raw, pacing)
        return SendResult(sent=True, bytes_sent=_payload_len(raw))
    except (ConnectionRefusedError, OSError) as e:
        raise RuntimeError(
            f"Cannot connect to serial port at {tcp_host}:{tcp_port}: {e}"
        )
    finally:
        try:
            sock.close()
        except Exception:
            pass


def _send_shared(
    reader: ConsoleReader,
    raw: Union[bytes, list[bytes]],
    capture_timeout: Optional[float],
    capture_until: Optional[str],
    pacing: Optional[SendPacing],
    touching: Optional[Callable[[], None]],
) -> SendResult:
    """Send, and capture the response if asked, over the connection this
    process already has (#133)."""
    pattern = re.compile(capture_until) if capture_until else None
    _await_console(reader, CONSOLE_WAIT_SECONDS)

    def send(sock: socket.socket) -> None:
        if touching is not None:
            touching()
        _write_payload(sock, raw, pacing)

    result = SendResult(sent=True, bytes_sent=_payload_len(raw))
    if capture_timeout is None:
        reader.write(send)
        return result

    console = reader.subscribe()
    try:
        reader.write(send)
        lines, matched, elapsed = _read_lines(
            console, time.monotonic(), capture_timeout, pattern
        )
    finally:
        reader.remove(console)
    result.capture = CaptureResult(
        output="\n".join(lines),
        lines=len(lines),
        pattern_matched=matched is not None,
        elapsed_seconds=round(elapsed, 1),
        gaps=console.gaps,
    )
    return result


def _send_and_capture(
    tcp_host: str,
    tcp_port: int,
    raw_data: Union[bytes, list[bytes]],
    timeout: float,
    until_pattern: Optional[str] = None,
    pacing: Optional[SendPacing] = None,
    touching=None,
) -> SendResult:
    """Send data then capture response on the same connection
    (``touching()`` just before the data is written)."""
    compiled_pattern = None
    if until_pattern:
        compiled_pattern = re.compile(until_pattern)

    sock = connect(tcp_host, tcp_port)
    try:
        # Drain stale data (100ms)
        sock.setblocking(False)
        drain_end = time.monotonic() + 0.1
        while time.monotonic() < drain_end:
            readable, _, _ = select.select([sock], [], [], 0.05)
            if readable:
                try:
                    sock.recv(4096)
                except BlockingIOError:
                    pass

        # Send data
        sock.setblocking(True)
        sock.settimeout(5.0)
        if touching is not None:
            touching()
        _write_payload(sock, raw_data, pacing)
        bytes_sent = _payload_len(raw_data)

        # Capture response
        sock.setblocking(False)
        captured_lines, matched, elapsed = _read_lines(
            sock, time.monotonic(), timeout, compiled_pattern
        )

        capture = CaptureResult(
            output="\n".join(captured_lines),
            lines=len(captured_lines),
            pattern_matched=matched is not None,
            elapsed_seconds=round(elapsed, 1),
        )

        return SendResult(sent=True, bytes_sent=bytes_sent, capture=capture)

    except (ConnectionRefusedError, OSError) as e:
        raise RuntimeError(
            f"Cannot connect to serial port at {tcp_host}:{tcp_port}: {e}"
        )
    finally:
        try:
            sock.close()
        except Exception:
            pass
