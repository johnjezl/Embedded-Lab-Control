"""
One reader per serial console, shared within this process (#133, D029).

ser2net accepts one connection per port here (its default), so whoever
reads a console keeps everyone else off it. A capture that runs for hours
would therefore stop serial_send, serial_capture and boot_test on its
board. Instead one :class:`ConsoleReader` owns the connection and hands
every byte to its subscribers: a file (:mod:`labctl.serial.file_capture`),
a running capture, a boot test. The connection stays open through the
board's power cycles, so nothing is lost at the boundary; if it drops (a
USB adapter powered by the board, a ser2net restart), the reader connects
again and counts a gap.

Only this process shares it: another one (the CLI, another agent's stdio
server) is refused by ser2net meanwhile, as during any capture.
"""

import logging
import re
import select
import socket
import threading
import time
from collections import deque
from datetime import datetime
from typing import Callable, Optional

from labctl.core import timeutil

logger = logging.getLogger(__name__)

CONNECT_TIMEOUT_SECONDS = 5.0
#: ser2net accepts a connection to a port in use, says so and hangs up. A
#: connection that is closed within this time is a refusal, not a console.
REFUSAL_WINDOW_SECONDS = 0.3
#: What it says then ("Port already in use", "Device open failure: ...").
#: Other text is the console's, whatever happens next.
_REFUSAL_TEXT = re.compile(rb"in use|fail", re.IGNORECASE)
RECONNECT_SECONDS = 0.5
#: A connection lost sooner than this is made again only after
#: RECONNECT_SECONDS: a server that hangs up on each one isn't hammered.
SHORT_LIVED_SECONDS = 5.0


class ConsoleError(RuntimeError):
    """The console can't be opened or written to."""


class ConsoleInUseError(ConsoleError):
    """The server hung up on a new connection, saying the port is in use."""


class Subscription:
    """The console's output from one moment on, for one consumer. It is
    read like a socket (:meth:`recv_within`); a reader that reconnects
    never ends it."""

    def __init__(self, reader: Optional["ConsoleReader"] = None):
        self.reader = reader  # None until it is given to one
        self.gaps = 0
        self._away = False
        # When the oldest byte the last recv_within returned had come
        # (time.monotonic())
        self.arrived_at = 0.0
        self._pending_since = 0.0
        self._chunks: deque[bytes] = deque()
        self._ready = threading.Condition()

    def feed(self, data: bytes) -> None:
        with self._ready:
            if not self._chunks:
                self._pending_since = time.monotonic()
            self._chunks.append(data)
            self._ready.notify_all()

    def lost(self, at: datetime) -> None:
        self.gaps += 1
        self._away = True

    def back(self, at: datetime) -> None:
        self._away = False

    def restart(self) -> None:
        """Forget what came so far (not that the console is away now)."""
        with self._ready:
            self._chunks.clear()
            self.gaps = int(self._away)

    @property
    def pending(self) -> bool:
        """Something has come that wasn't read yet."""
        return bool(self._chunks)

    def recv_within(self, seconds: float) -> Optional[bytes]:
        """What has come, waiting up to ``seconds``; None if nothing did."""
        with self._ready:
            if not self._ready.wait_for(lambda: self._chunks, seconds):
                return None
            data = b"".join(self._chunks)
            self._chunks.clear()
            self.arrived_at = self._pending_since
            return data


def _connect(host: str, port: int) -> socket.socket:
    """A connection to the console; ConsoleError if it is refused. (Tests
    replace this: port 4000 on a lab host is a real board.)"""
    try:
        sock = socket.create_connection((host, port), CONNECT_TIMEOUT_SECONDS)
    except OSError as e:
        raise ConsoleError(
            f"Cannot connect to serial port at {host}:{port}: {e}"
        ) from e
    try:
        refusal = _refusal(sock)
    except OSError as e:
        refusal = str(e)
    if refusal is not None:
        sock.close()
        in_use = "in use" in refusal.lower()
        raise (ConsoleInUseError if in_use else ConsoleError)(
            f"The serial port at {host}:{port} closed the connection"
            + (f": {refusal}" if refusal else "")
            + ". Another program may be using it (a console or a capture in "
            "another labctl process)."
        )
    return sock


def connect(host: str, port: int) -> socket.socket:
    """:func:`_connect`, tried once more if the port is in use: ser2net
    takes a moment to free one that was just closed (by the call before
    this one, say)."""
    try:
        return _connect(host, port)
    except ConsoleInUseError:
        time.sleep(RECONNECT_SECONDS)
        return _connect(host, port)


def _refusal(sock: socket.socket) -> Optional[str]:
    """What the server said before it hung up on a new connection, or None
    while the connection stands. Nothing is taken from the stream then."""
    end = time.monotonic() + REFUSAL_WINDOW_SECONDS
    while (left := end - time.monotonic()) > 0:
        readable, _, _ = select.select([sock], [], [], left)
        if not readable:
            return None
        said = sock.recv(4096, socket.MSG_PEEK)
        if not said:
            return ""
        if not _REFUSAL_TEXT.search(said):
            return None
        # A refusal, if the server hangs up behind it.
        poller = select.poll()
        poller.register(sock, select.POLLRDHUP)
        if poller.poll(max(0, end - time.monotonic()) * 1000):
            return said.decode("utf-8", "replace").strip()[:200]
        return None
    return None


class ConsoleReader:
    """The connection to one console and the thread that reads it. Made and
    ended by :func:`open_console`."""

    def __init__(self, host: str, port: int):
        self.host = host
        self.port = port
        self.users = 0
        self._subscribers: list = []
        self._lock = threading.Lock()  # subscribers and the socket
        self._write_lock = threading.Lock()  # one writer at a time
        self._sock: Optional[socket.socket] = None
        self._attached_at = 0.0
        self._stop = threading.Event()
        self._connected = threading.Event()
        self.last_error = ""
        # The last attempt to connect was refused because of another program
        self.in_use = False
        # Since when the connection is down (under _lock), while reading.
        self._lost_at: Optional[datetime] = None
        self._thread: Optional[threading.Thread] = None

    # -- lifecycle (under _CONSOLES_LOCK) ------------------------------------

    def start(self, *, must_connect: bool) -> None:
        """Connect and read. With ``must_connect`` a refusal raises
        ConsoleError; without, the reader keeps trying."""
        try:
            self._attach(connect(self.host, self.port))
        except ConsoleError as e:
            self._note_error(e)
            if must_connect:
                raise
            self._lost_at = timeutil.now()
        self._thread = threading.Thread(
            target=self._run, daemon=True, name=f"console-{self.host}:{self.port}"
        )
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join()
        self._detach()

    # -- consumers -----------------------------------------------------------

    @property
    def connected(self) -> bool:
        return self._connected.is_set()

    def wait_connected(self, seconds: float) -> bool:
        return self._connected.wait(seconds)

    def subscribe(self) -> Subscription:
        subscription = Subscription(self)
        self.add(subscription)
        return subscription

    def add(self, subscriber) -> None:
        """Hand every byte from now on to ``subscriber.feed(data)``, and
        each outage to ``subscriber.lost(at)`` when it starts (or now, if
        there is one) and ``subscriber.back(at)`` when it ends."""
        with self._lock:
            self._subscribers.append(subscriber)
            if self._lost_at is not None:
                subscriber.lost(timeutil.now())

    def remove(self, subscriber) -> None:
        """After this returns, ``subscriber`` is not called again."""
        with self._lock:
            if subscriber in self._subscribers:
                self._subscribers.remove(subscriber)

    def write(self, send: Callable[[socket.socket], None]) -> None:
        """Call ``send`` with the connection, one writer at a time."""
        with self._write_lock:
            sock = self._sock
            if sock is None:
                raise ConsoleError(self.last_error or "The console is not connected")
            try:
                send(sock)
            except OSError as e:
                raise ConsoleError(f"Writing to the console failed: {e}") from e

    # -- the reading thread --------------------------------------------------

    def _note_error(self, e: ConsoleError) -> None:
        self.last_error = str(e)
        self.in_use = isinstance(e, ConsoleInUseError)

    def _attach(self, sock: socket.socket) -> None:
        self.in_use = False
        sock.settimeout(CONNECT_TIMEOUT_SECONDS)  # for writers
        self._sock = sock
        self._attached_at = time.monotonic()
        self._connected.set()

    def _detach(self) -> None:
        sock, self._sock = self._sock, None
        self._connected.clear()
        if sock is not None:
            sock.close()

    def _run(self) -> None:
        while not self._stop.is_set():
            if self._sock is None:
                if not self._reconnect():
                    continue
                with self._lock:
                    self._lost_at = None
                    for subscriber in self._subscribers:
                        subscriber.back(timeutil.now())
            data = self._read()
            if data is None:
                continue
            if not data:
                self.last_error = (
                    f"The console connection to {self.host}:{self.port} was lost"
                )
                logger.warning("%s; reconnecting", self.last_error)
                self._detach()
                with self._lock:
                    self._lost_at = timeutil.now()
                    for subscriber in self._subscribers:
                        subscriber.lost(self._lost_at)
                if time.monotonic() - self._attached_at < SHORT_LIVED_SECONDS:
                    self._stop.wait(RECONNECT_SECONDS)
                continue
            with self._lock:
                for subscriber in self._subscribers:
                    try:
                        subscriber.feed(data)
                    except Exception:
                        logger.exception("A console subscriber failed")

    def _read(self) -> Optional[bytes]:
        """Data, None if there was none just now, b"" once it is closed."""
        try:
            readable, _, _ = select.select([self._sock], [], [], 0.2)
            return self._sock.recv(65536) if readable else None
        except (OSError, ValueError):
            return b""

    def _reconnect(self) -> bool:
        try:
            self._attach(_connect(self.host, self.port))
            return True
        except ConsoleError as e:
            self._note_error(e)
            self._stop.wait(RECONNECT_SECONDS)
            return False


_CONSOLES: dict[tuple[str, int], ConsoleReader] = {}
_CONSOLES_LOCK = threading.Lock()


def open_console(
    host: str, port: int, *, must_connect: bool = True, subscriber=None
) -> ConsoleReader:
    """This process's reader of the console, started if there is none.
    Every open needs its :func:`close_console`. ``subscriber`` is added
    before a new reader starts, so it misses nothing."""
    with _CONSOLES_LOCK:
        reader = _CONSOLES.get((host, port))
        if reader is None:
            reader = ConsoleReader(host, port)
            if subscriber is not None:
                reader.add(subscriber)
            reader.start(must_connect=must_connect)
            _CONSOLES[(host, port)] = reader
        elif subscriber is not None:
            reader.add(subscriber)
        reader.users += 1
        return reader


def close_console(reader: ConsoleReader) -> None:
    """Done with ``reader``; the last user's close ends the connection."""
    with _CONSOLES_LOCK:
        reader.users -= 1
        if reader.users > 0:
            return
        _CONSOLES.pop((reader.host, reader.port), None)
        reader.close()


def shared_console(host: str, port: int) -> Optional[ConsoleReader]:
    """The reader, opened for the caller, if this process is already
    reading the console; None otherwise (connect directly then)."""
    with _CONSOLES_LOCK:
        reader = _CONSOLES.get((host, port))
        if reader is not None:
            reader.users += 1
        return reader
