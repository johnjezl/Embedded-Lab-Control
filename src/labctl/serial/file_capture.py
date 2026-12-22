"""
Console output captured straight to a file (#133, D029).

A :class:`FileCapture` subscribes to its console's shared reader and writes
each byte as it comes, unbuffered, until it is stopped or has to end: its
time limit, a lost claim, a full disk, a write error. It keeps the
caller's claim on the board alive meanwhile, which is why it always has a
time limit.
"""

import logging
import os
import secrets
import threading
import time
from collections import OrderedDict
from datetime import datetime
from typing import Any, Callable, Optional

from labctl.core import timeutil
from labctl.serial.console import close_console, open_console

logger = logging.getLogger(__name__)

#: A capture ends rather than fill the disk below this.
FREE_SPACE_RESERVE_BYTES = 1 << 30
#: Between a running capture's checks (time limit, claim, disk).
CHECK_SECONDS = 5.0
#: Finished captures kept for serial_capture_status, per process.
KEPT_FINISHED = 100
#: Gaps listed per capture; more are only counted.
LISTED_GAPS = 100


class FileCapture:
    """One capture. ``fd`` is an open file to write to, which this closes.
    ``check`` returns why the capture must end (a lost claim), or None;
    ``on_end`` runs once when it has ended."""

    def __init__(
        self,
        *,
        port_name: str,
        sbc_name: Optional[str],
        sbc_id: Optional[int] = None,
        path: str,
        fd: int,
        host: str,
        tcp_port: int,
        max_seconds: float,
        owner: Any = None,
        check: Callable[[], Optional[str]] = lambda: None,
        on_end: Callable[[], None] = lambda: None,
    ):
        self.id = f"cap-{secrets.token_hex(4)}"
        self.port_name = port_name
        self.sbc_name = sbc_name
        self.sbc_id = sbc_id
        self.path = path
        self.host = host
        self.tcp_port = tcp_port
        self.max_seconds = max_seconds
        self.owner = owner
        self.bytes_written = 0
        self.started_at: Optional[datetime] = None
        self.ended_at: Optional[datetime] = None
        self.end_reason: Optional[str] = None
        self.gaps: list[dict] = []  # the first LISTED_GAPS
        self.gap_count = 0
        self._open_gap: dict = {}
        self._fd = fd
        self._check = check
        self._on_end = on_end
        self._wake = threading.Event()
        self._done = threading.Event()
        self._reason: Optional[str] = None
        self._reader = None

    @property
    def running(self) -> bool:
        return not self._done.is_set()

    # -- the console's thread ------------------------------------------------

    def feed(self, data: bytes) -> None:
        if self._reason is not None:
            return
        try:
            view = memoryview(data)
            while view:
                n = os.write(self._fd, view)
                self.bytes_written += n
                view = view[n:]
        except OSError as e:
            self._end(f"writing the file failed: {e.strerror or e}")

    def lost(self, at: datetime) -> None:
        self._open_gap = {
            "at_byte": self.bytes_written,
            "lost_at": timeutil.iso(at),
            "back_at": None,  # still away, or until the capture's end
        }
        self.gap_count += 1
        if len(self.gaps) < LISTED_GAPS:
            self.gaps.append(self._open_gap)

    def back(self, at: datetime) -> None:
        self._open_gap["back_at"] = timeutil.iso(at)

    # -- lifecycle -----------------------------------------------------------

    def start(self) -> "FileCapture":
        """Raises ConsoleError (and closes the file) if the console can't
        be opened."""
        try:
            self._refuse_full_disk()
            self.started_at = timeutil.now()
            self._reader = open_console(self.host, self.tcp_port, subscriber=self)
        except BaseException:
            os.close(self._fd)
            raise
        self._deadline = time.monotonic() + self.max_seconds
        threading.Thread(
            target=self._watch, daemon=True, name=f"file-capture-{self.id}"
        ).start()
        return self

    def stop(self, reason: str = "stopped") -> None:
        """End it and wait until the file is complete. A capture that has
        ended keeps its own reason."""
        self._end(reason)
        self._done.wait()

    def recheck(self) -> None:
        """End it now if its next check would."""
        reason = self._check() if self.running else None
        if reason:
            self.stop(str(reason))

    def _end(self, reason: str) -> None:
        if self._reason is None:
            self._reason = reason
        self._wake.set()

    def _free_bytes(self) -> int:
        fs = os.fstatvfs(self._fd)
        return fs.f_bavail * fs.f_frsize

    def _refuse_full_disk(self) -> None:
        if self._free_bytes() < FREE_SPACE_RESERVE_BYTES:
            raise RuntimeError(
                f"less than {FREE_SPACE_RESERVE_BYTES >> 20} MiB free where "
                f"{self.path} is"
            )

    def _why_end(self) -> Optional[str]:
        if time.monotonic() >= self._deadline:
            return f"time limit ({self.max_seconds / 60:g} min) reached"
        if self._free_bytes() < FREE_SPACE_RESERVE_BYTES:
            return f"less than {FREE_SPACE_RESERVE_BYTES >> 20} MiB disk space left"
        return self._check()

    def _watch(self) -> None:
        try:
            while not self._wake.wait(
                max(0.0, min(CHECK_SECONDS, self._deadline - time.monotonic()))
            ):
                reason = self._why_end()
                if reason:
                    self._end(str(reason))
        except Exception as e:
            logger.exception("File capture %s failed", self.id)
            self._end(f"internal error: {e}")
        finally:
            self._finish()

    def _finish(self) -> None:
        # Unsubscribed first: nothing writes to the descriptor after this.
        self._reader.remove(self)
        self.ended_at = timeutil.now()
        self.end_reason = self._reason
        for finish in (os.fsync, os.close):  # close can report a lost write too
            try:
                finish(self._fd)
            except OSError as e:
                self.end_reason = f"{self.end_reason}; finishing the file failed: {e}"
        for done in (lambda: close_console(self._reader), self._on_end):
            try:
                done()
            except Exception:
                logger.exception("Ending file capture %s", self.id)
        self._done.set()

    def to_dict(self) -> dict:
        return {
            "capture_id": self.id,
            "status": "running" if self.running else "ended",
            "connected": self.running and self._reader.connected,
            "port_name": self.port_name,
            "sbc_name": self.sbc_name,
            "path": self.path,
            "bytes": self.bytes_written,
            "started_at": timeutil.iso(self.started_at),
            "ended_at": timeutil.iso(self.ended_at),
            "end_reason": self.end_reason,
            "max_minutes": self.max_seconds / 60,
            "gap_count": self.gap_count,
            "gaps": [dict(g) for g in self.gaps],
        }


class Captures:
    """This process's captures: the running ones and the last finished."""

    def __init__(self):
        self._lock = threading.Lock()
        self._all: OrderedDict[str, FileCapture] = OrderedDict()

    def add(self, capture: FileCapture) -> None:
        with self._lock:
            self._all[capture.id] = capture
            finished = [i for i, c in self._all.items() if not c.running]
            for old in finished[: max(0, len(finished) - KEPT_FINISHED)]:
                del self._all[old]

    def get(self, capture_id: str) -> Optional[FileCapture]:
        with self._lock:
            return self._all.get(capture_id)

    def all(self) -> list[FileCapture]:
        with self._lock:
            return list(self._all.values())

    def running_on(self, host: str, tcp_port: int) -> Optional[FileCapture]:
        for capture in self.all():
            if capture.running and (capture.host, capture.tcp_port) == (host, tcp_port):
                return capture
        return None
