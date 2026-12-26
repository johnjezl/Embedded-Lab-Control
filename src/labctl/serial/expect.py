"""
Wait for a pattern on a console, then send at once (#83, D032).

Firmware takes some keys only for a moment after its prompt (UEFI's F11,
U-Boot's autoboot countdown), too short for a caller who reads the output
and then decides to send. Here one call listens through this process's
shared reader (:mod:`labctl.serial.console`) and writes as soon as the
pattern appears.
"""

import math
import re
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from labctl.serial.capture import CaptureResult, _payload_len, _read_lines
from labctl.serial.capture import _write_payload as _write
from labctl.serial.console import (
    ConsoleError,
    ConsoleInUseError,
    Subscription,
    close_console,
    open_console,
)
from labctl.serial.keys import send_parts

#: The longest wait, and the longest capture after it: both keep the
#: console and the caller's claim.
MAX_SECONDS = 3600.0
#: How soon a cancelled call is noticed.
POLL_SECONDS = 0.25
#: How often the caller's right to go on is checked during the wait.
CHECK_SECONDS = 5.0
#: A console that came back "in use" for this long was taken by another
#: program; right after a drop, ser2net may not have freed it yet.
TAKEN_SECONDS = 2.0
#: Lines of output reported when the pattern never came.
LAST_LINES = 20
#: What is kept of a line without an end (a screen drawn with escape
#: sequences): each read tries the pattern on all of it.
MAX_LINE_BYTES = 64 * 1024


class NotSentError(RuntimeError):
    """The wait ended with nothing sent: ``code`` says why."""

    def __init__(self, code: str, message: str, **details: Any):
        super().__init__(message)
        self.code = code
        self.details = details


class SendFailedError(ConsoleError):
    """The write failed after it began: some of the data may be out."""


@dataclass
class ExpectSendResult:
    """What was sent, and how soon after the match."""

    matched_line: str
    waited_seconds: float
    bytes_sent: int
    send_delay_ms: float
    within_ms: float
    # Came after the matched line but before the first byte was sent
    output_before_send: str = ""
    # Times the console connection was lost and made again meanwhile
    gaps: int = 0
    capture: Optional[CaptureResult] = None
    # Why the capture ended before its time, if it did
    capture_ended: str = ""

    @property
    def deadline_met(self) -> bool:
        return self.send_delay_ms <= self.within_ms

    def to_dict(self) -> dict:
        result = {
            "sent": True,
            "bytes_sent": self.bytes_sent,
            "matched_line": self.matched_line,
            "waited_seconds": round(self.waited_seconds, 1),
            "send_delay_ms": round(self.send_delay_ms, 1),
            "within_ms": self.within_ms,
            "deadline_met": self.deadline_met,
            "console_gaps": self.gaps,
        }
        if self.output_before_send:
            result["output_before_send"] = self.output_before_send
        if self.capture is not None:
            result["capture"] = {
                "output": self.capture.output,
                "lines": self.capture.lines,
                "pattern_matched": self.capture.pattern_matched,
                "elapsed_seconds": self.capture.elapsed_seconds,
            }
            if self.capture_ended:
                result["capture"]["ended_early"] = self.capture_ended
        return result


class Listener(Subscription):
    """The console's output, knowing when each piece came. A line that a
    lost connection cut ends there: the next connection's output is no
    part of it."""

    def __init__(self) -> None:
        super().__init__(None)  # listen() gives it its reader
        # Of the last next_chunk: when it came (time.monotonic()), and
        # after how many gaps
        self.arrived_at = 0.0
        self.arrived_gaps = 0
        self._times: deque[tuple[float, int]] = deque()
        self._mid_line = False
        self._ends: Callable[[], Optional[str]] = lambda: None
        # Output from after more gaps than this isn't handed out yet
        self._checked_gaps = math.inf
        #: Why :meth:`read_while` ended the reading, or holds output back.
        self.ended = ""

    def read_while(
        self,
        abandoned: Callable[[], Optional[str]],
        lost: Callable[[bool], Optional[str]],
        gaps: int,
    ) -> None:
        """From now on :meth:`recv_within` reports the end of the stream
        once one of these gives a reason: ``abandoned()`` is asked each
        time, ``lost(False)`` every CHECK_SECONDS. What a new connection
        brings is held back until ``lost(True)``, asked after it came, finds
        nothing wrong; it raises if it can't tell, and is asked again.
        ``gaps``: how many there were on the connection last checked."""
        checked_at = time.monotonic()
        self._checked_gaps = gaps

        def ends() -> Optional[str]:
            nonlocal checked_at
            reason = abandoned()
            if reason:
                return reason
            with self._ready:
                gaps = self._times[0][1] if self._times else 0
            new = gaps > self._checked_gaps
            if not new and time.monotonic() - checked_at < CHECK_SECONDS:
                return None
            try:
                reason = lost(new)
            except Exception as e:  # e.g. a busy database
                self.ended = (
                    "the port couldn't be checked after the console connection "
                    f"was lost: {e}"
                )
                time.sleep(POLL_SECONDS)
                return None
            checked_at = time.monotonic()
            if new:
                self._checked_gaps = gaps
                self.ended = ""
            return reason

        self._ends = ends

    def feed(self, data: bytes) -> None:
        with self._ready:
            self._times.append((time.monotonic(), self.gaps))
            self._mid_line = not data.endswith(b"\n")
            super().feed(data)

    def lost(self, at) -> None:
        if self._mid_line:
            self.feed(b"\n")  # still the old connection's
        super().lost(at)

    def next_chunk(self, seconds: float) -> Optional[bytes]:
        """The oldest piece not read yet, waiting up to ``seconds``."""
        with self._ready:
            if not self._ready.wait_for(lambda: self._chunks, seconds):
                return None
            self.arrived_at, self.arrived_gaps = self._times.popleft()
            return self._chunks.popleft()

    def take_until(self, at: float) -> bytes:
        """What came by ``at`` and wasn't read yet."""
        taken = []
        with self._ready:
            while self._times and self._times[0][0] <= at:
                self._times.popleft()
                taken.append(self._chunks.popleft())
        return b"".join(taken)

    def recv_within(self, seconds: float) -> Optional[bytes]:
        # Without holding _ready: the checks take a while, and the reader
        # mustn't wait for them.
        with self._ready:
            self._ready.wait_for(lambda: self._chunks, seconds)
        reason = self._ends()
        if reason:
            self.ended = reason
            return b""
        with self._ready:
            taken = []
            while self._times and self._times[0][1] <= self._checked_gaps:
                self._times.popleft()
                taken.append(self._chunks.popleft())
        return b"".join(taken) or None


def listen(host: str, port: int) -> Listener:
    """The console's output from now on; end with :func:`stop_listening`.
    ConsoleInUseError if another program has the port. One that can't be
    opened yet isn't an error: a USB console may come up with its board."""
    # Subscribed before a new reader starts, so that nothing is missed
    console = Listener()
    reader = open_console(host, port, must_connect=False, subscriber=console)
    console.reader = reader
    if reader.in_use and not reader.connected:
        error = reader.last_error
        stop_listening(console)
        raise ConsoleInUseError(error)
    return console


def stop_listening(console: Listener) -> None:
    console.reader.remove(console)
    close_console(console.reader)


def _text(raw: bytes) -> str:
    return raw.decode("utf-8", errors="replace").rstrip()


def _regex(name: str, pattern: str) -> re.Pattern:
    try:
        return re.compile(pattern)
    except re.error as e:
        raise ValueError(f"{name} is not a valid regex: {e}") from None


def _in_bounds(name: str, value: float, most: float) -> None:
    if not (math.isfinite(value) and 0 < value <= most):
        raise ValueError(f"{name} must be over 0 and at most {most:g} (got {value:g})")


@dataclass
class ExpectSend:
    """One wait and its send. Make it with :meth:`build`."""

    expect: re.Pattern
    parts: list[bytes]
    within_ms: float
    expect_timeout: float
    capture_timeout: Optional[float]
    capture_until: Optional[re.Pattern]
    # The last lines before the match, for a wait that found none
    _seen: deque = field(default_factory=lambda: deque(maxlen=LAST_LINES))

    @classmethod
    def build(
        cls,
        *,
        expect: str,
        data: str = "",
        newline: Optional[bool] = None,
        keys: Optional[list[str]] = None,
        data_hex: Optional[str] = None,
        within_ms: float = 500.0,
        expect_timeout: float = 90.0,
        capture_timeout: Optional[float] = None,
        capture_until: Optional[str] = None,
    ) -> "ExpectSend":
        """Checks the arguments (:func:`send_parts` for what to send);
        ValueError if they make no sense."""
        if not expect:
            raise ValueError("expect can't be empty: it would match anything")
        _in_bounds("within_ms", within_ms, MAX_SECONDS * 1000)
        _in_bounds("expect_timeout", expect_timeout, MAX_SECONDS)
        if capture_timeout is not None:
            _in_bounds("capture_timeout", capture_timeout, MAX_SECONDS)
        elif capture_until:
            raise ValueError("capture_until needs capture_timeout")
        # serial_send with nothing given sends Enter; here that is more
        # likely a forgotten argument, and Enter picks a menu's default.
        given = data or keys is not None or data_hex is not None or newline
        parts = send_parts(data, newline, keys, data_hex) if given else []
        if not parts:
            raise ValueError("nothing to send: give data, keys or data_hex")
        return cls(
            expect=_regex("expect", expect),
            parts=parts,
            within_ms=within_ms,
            expect_timeout=expect_timeout,
            capture_timeout=capture_timeout,
            capture_until=(
                _regex("capture_until", capture_until) if capture_until else None
            ),
        )

    def run(
        self,
        console: Listener,
        *,
        abandoned: Callable[[], Optional[str]] = lambda: None,
        refusal: Callable[[bool], None] = lambda sending: None,
        lost: Callable[[bool], Optional[str]] = lambda strict: None,
        on_sent: Callable[[], None] = lambda: None,
        target=None,
    ) -> ExpectSendResult:
        """Wait, send, and capture the response if asked.

        ``abandoned()`` (cheap, asked often) gives a reason to do nothing
        more; ``refusal(sending)`` raises NotSentError if the caller may no
        longer act on the board, and is asked every CHECK_SECONDS and, with
        ``sending`` true, right before the send, once no other call is
        writing to the console. ``lost(strict)`` gives a reason to end the
        capture early (see :meth:`Listener.read_while`): the board or its
        console is no longer the caller's. The write alone is recorded
        against ``target``, as ``serial_send``.

        Raises NotSentError; ConsoleError when the console was not there;
        SendFailedError when it went away during the write."""
        start = time.monotonic()
        line, ended, rest = self._await_match(console, start, abandoned, refusal, lost)
        matched_at = console.arrived_at
        gaps_then = console.arrived_gaps
        sent_at = 0.0

        def send(sock) -> None:
            """Under the reader's write lock, which another call may have
            held for a while: so the last checks are made here."""
            refusal(True)
            reason = abandoned()
            if reason:
                raise NotSentError("cancelled", reason)
            # A connection made since the match is no answer to it: the
            # board may be in another state by now.
            if console.gaps != gaps_then or not console.reader.is_current(sock):
                raise ConsoleError(
                    "The console connection was lost between the match and the send"
                )

            def write(touching: Callable[[], None] = lambda: None) -> int:
                nonlocal sent_at
                touching()
                sent_at = time.monotonic()
                _write(sock, self.parts)
                return sent

            if target is None:
                write()
            else:
                target.run_shared(
                    "serial_send", write, summary=lambda n: {"bytes_sent": n}
                )

        sent = _payload_len(self.parts)
        try:
            console.reader.write(send)
        except ConsoleError as e:
            if not sent_at:
                raise
            raise SendFailedError(f"{e}. Some of the data may have been sent") from e
        on_sent()

        # What had come by then is no response to what was sent.
        rest += console.take_until(sent_at)
        if not ended:  # the rest of the matched line, as far as it came
            more, _, rest = rest.partition(b"\n")
            line += more
        result = ExpectSendResult(
            matched_line=_text(line),
            # It may have come while the caller was still getting ready
            waited_seconds=max(0.0, matched_at - start),
            bytes_sent=sent,
            send_delay_ms=(sent_at - matched_at) * 1000,
            within_ms=self.within_ms,
            output_before_send=_text(rest).replace("\r\n", "\n"),
        )
        if self.capture_timeout is not None:
            console.read_while(abandoned, lost, gaps_then)
            lines, matched, elapsed = _read_lines(
                console, time.monotonic(), self.capture_timeout, self.capture_until
            )
            result.capture = CaptureResult(
                output="\n".join(lines),
                lines=len(lines),
                pattern_matched=matched is not None,
                elapsed_seconds=round(elapsed, 1),
            )
            result.capture_ended = console.ended
        result.gaps = console.gaps
        return result

    def _await_match(
        self,
        console: Listener,
        start: float,
        abandoned: Callable[[], Optional[str]],
        refusal: Callable[[bool], None],
        lost: Callable[[bool], Optional[str]],
    ) -> tuple[bytes, bool, bytes]:
        """The line that matched (so far), whether it has ended, and what
        came with it after its end."""
        reader = console.reader
        deadline = start + self.expect_timeout
        next_check = start + CHECK_SECONDS
        taken_since: Optional[float] = None
        buffer = b""
        while True:
            reason = abandoned()
            if reason:
                raise NotSentError("cancelled", reason)
            now = time.monotonic()
            if now >= next_check:
                refusal(False)
                next_check = time.monotonic() + CHECK_SECONDS
            if reader.connected or not reader.in_use:
                taken_since = None
            elif taken_since is None:
                taken_since = now
            elif now - taken_since >= TAKEN_SECONDS:
                raise ConsoleInUseError(reader.last_error)

            left = deadline - time.monotonic()
            data = console.next_chunk(max(0.0, min(left, POLL_SECONDS)))
            # What came by the deadline counts, also when it is read later
            # (a check took long); what came after it never does.
            if console.arrived_at > deadline or (data is None and left <= 0):
                if console.gaps:
                    # Whose output came since? Only this board's is reported.
                    refusal(False)
                    try:
                        reason = lost(True)
                    except Exception:  # e.g. a busy database: can't tell
                        self._seen.clear()
                        buffer = b""
                    else:
                        if reason:
                            raise NotSentError("stopped", reason)
                raise self._timed_out(console, buffer)
            if not data:
                continue
            *complete, buffer = (buffer + data).split(b"\n")
            for i, line in enumerate(complete):
                if self.expect.search(_text(line)):
                    return line, True, b"\n".join([*complete[i + 1 :], buffer])
                self._seen.append(_text(line))
            # A prompt has no newline
            buffer = buffer[-MAX_LINE_BYTES:]
            if buffer and self.expect.search(buffer.decode("utf-8", "replace")):
                return buffer, False, b""

    def _timed_out(self, console: Listener, partial: bytes) -> Exception:
        reader = console.reader
        if not reader.connected and not (self._seen or partial):
            return ConsoleError(reader.last_error or "The console is not connected")
        message = (
            f"No line matched {self.expect.pattern!r} within "
            f"{self.expect_timeout:g} s"
        )
        if not reader.connected:
            message += f"; the console is not connected now ({reader.last_error})"
        last = [*self._seen, *([_text(partial)] if partial else [])]
        return NotSentError(
            "expect_timeout",
            message,
            last_output="\n".join(last[-LAST_LINES:]),
            console_gaps=console.gaps,
        )
