"""Write an SD card so that the write can always be stopped (#71, D022).

labctl runs unprivileged and may run only ``sudo mount umount dd sync
partprobe parted blkid`` (#47): no ``sudo kill``, no ``sudo timeout``, and
it can't signal a root ``dd`` itself. So the writer is built to be stopped
from outside, without root:

- labctl feeds ``sudo -n dd`` through a pipe it owns, for raw images too.
  Closing that pipe ends dd once it has read what is left in it (up to
  the pipe's 64 KiB, written as one more short block), with no signal at
  all. A decompressor (``xz``/``gzip``) is labctl's own
  unprivileged child, which it can always kill.
- labctl also sends SIGTERM to the ``sudo`` process, which the invoking
  user may signal (sudo keeps the caller's real uid; kill(2)). sudo
  relays it to dd (sudo(8), "Signal handling"). dd doesn't catch SIGTERM,
  so it dies as soon as its current write returns. labctl never sends
  SIGKILL to sudo: sudo can't relay that, so dd would be orphaned, and
  labctl would lose the only process that tells it when dd has exited.
- dd counts as stopped only when sudo has been reaped (sudo exits only
  after its command has, sudo(8) "Process model"), and no ``dd
  of=<card>`` is left in /proc, which anyone may read.

When the writer can't be confirmed stopped within the grace period, the
caller hears so plainly (:class:`CardWriteError` with ``writer_stopped``
False). A background reaper keeps signalling and waiting. The card stays
marked busy in this process, so it isn't switched, until the writer
exits. Callers keep the claim renewed until then
(:meth:`CardWriteError.wait_for_writer`).
"""

from __future__ import annotations

import enum
import logging
import os
import re
import select
import signal
import subprocess
import threading
from dataclasses import dataclass
from time import monotonic, sleep
from typing import Optional

logger = logging.getLogger(__name__)

#: Abort when the card has taken no data for this long. On the failing
#: card in #71 each write command took about 31 s.
DEFAULT_STALL_SECONDS = 90

#: After being told to stop, dd can only die when its current write
#: returns (uninterruptible I/O). With bs=4M and oflag=sync one write is
#: many device commands (a USB reader sends ~120 KiB each); on a card
#: failing each one after ~31 s (#71) that is minutes, so there the
#: "could not be confirmed stopped" path (reaper, claim kept) is the
#: likely outcome. This bounds how long the caller waits for an answer.
KILL_GRACE_SECONDS = 60

#: SIGTERM is sent again this often while waiting, in case the first one
#: arrived before sudo started the command.
RESIGNAL_SECONDS = 5

#: The default overall bound: this much time plus the image at this rate.
#: A healthy card writes 10-40 MB/s; the stall check catches a dead one
#: long before this. Compressed images are assumed to expand this much.
TIMEOUT_BASE_SECONDS = 600
#: Never less than the old fixed bound: sparse images can expand far more
#: than COMPRESSION_ESTIMATE, and a dead card is caught by the stall check.
TIMEOUT_FLOOR_SECONDS = 1800
TIMEOUT_MIN_RATE = 1024 * 1024  # bytes per second
COMPRESSION_ESTIMATE = 8

#: After the caller has given up waiting, the reaper sends SIGTERM again
#: this often.
REAPER_RESIGNAL_SECONDS = 30

#: How long `sudo sync` and `sudo umount` (after file updates) may take.
SYNC_TIMEOUT_SECONDS = 120

_CHUNK = 1024 * 1024
_TICK = 0.25


class Cause(str, enum.Enum):
    """Why a write or flush of the card didn't finish."""

    TIMED_OUT = "timed_out"
    STALLED = "stalled"  # the card took no data for the stall timeout
    FAILED = "failed"
    INTERRUPTED = "interrupted"  # Ctrl-C, or the process is about to exit
    BUSY = "busy"  # refused: the card is in use, or still mounted


class WriterState(enum.Enum):
    """What became of the process that writes (or flushes) the card."""

    #: It never ran, so nothing was written.
    NEVER_RAN = "never_ran"
    #: Confirmed exited: nothing writes the card any more.
    STOPPED = "stopped"
    #: Told to stop, but not confirmed to have: it may still be writing.
    UNCONFIRMED = "unconfirmed"
    #: Not ours: another write holds the card, and ours didn't start.
    ANOTHER = "another"


@dataclass(frozen=True)
class CardOutcome:
    """How a card write or flush that didn't succeed ended (#129)."""

    cause: Cause
    writer: WriterState = WriterState.STOPPED
    #: What dd reported written; 0 when it never said.
    bytes_written: int = 0
    #: Stopping the writer was itself interrupted (a second Ctrl-C).
    stop_cut_short: bool = False

    @property
    def refused(self) -> bool:
        """The card was in use before this command touched it."""
        return self.cause is Cause.BUSY

    @property
    def still_writing(self) -> bool:
        """Something may be writing the card now: don't switch or pull it,
        and keep it reserved until ``CardWriteError.wait_for_writer``."""
        return self.writer in (WriterState.UNCONFIRMED, WriterState.ANOTHER)


# CardWriteError.kind
TIMED_OUT = Cause.TIMED_OUT
STALLED = Cause.STALLED
FAILED = Cause.FAILED
INTERRUPTED = Cause.INTERRUPTED
BUSY = Cause.BUSY

#: Set (by a signal handler) when this process is about to exit: why
#: write_image stops the write in progress and starts no other.
stopping: Optional[str] = None

BUSY_ADVICE = "the card may still be being written; don't switch or pull it"


class CardWriteError(RuntimeError):
    """A card write or flush failed, was stopped, or was refused.

    ``outcome`` says how it ended; the message is for people. ``kind``,
    ``writer_stopped`` and ``bytes_written`` are read from the outcome, and
    may be given in place of one. ``writer_stopped`` is False when a
    writing process could not be confirmed to have exited: the card may
    still be being written, and :meth:`wait_for_writer` returns once it has.
    """

    def __init__(
        self,
        message: str,
        *,
        outcome: Optional[CardOutcome] = None,
        kind: Optional[str] = None,
        writer_stopped: bool = True,
        bytes_written: int = 0,
        writer_exited: Optional[threading.Event] = None,
        watch_dev: Optional[str] = None,
        still_busy=None,
    ):
        super().__init__(message)
        if outcome is None:
            cause = Cause(kind)
            if cause is Cause.BUSY:
                state = WriterState.NEVER_RAN if writer_stopped else WriterState.ANOTHER
            else:
                state = (
                    WriterState.STOPPED if writer_stopped else WriterState.UNCONFIRMED
                )
            outcome = CardOutcome(cause, state, bytes_written)
        self.outcome = outcome
        self._writer_exited = writer_exited
        self._watch_dev = watch_dev
        # Polled by wait_for_writer when there is no event: a dd seen in
        # /proc (watch_dev), or a partition labctl left mounted.
        if still_busy is None and watch_dev is not None:
            still_busy = lambda: bool(dd_writers_on(watch_dev))  # noqa: E731
        self._still_busy = still_busy

    @property
    def kind(self) -> Cause:
        return self.outcome.cause

    @property
    def writer_stopped(self) -> bool:
        return not self.outcome.still_writing

    @property
    def bytes_written(self) -> int:
        return self.outcome.bytes_written

    def with_message(self, message: str) -> "CardWriteError":
        """The same outcome, told with ``message`` (a caller's context)."""
        return CardWriteError(
            message,
            outcome=self.outcome,
            writer_exited=self._writer_exited,
            watch_dev=self._watch_dev,
            still_busy=self._still_busy,
        )

    def wait_for_writer(self, timeout: Optional[float] = None) -> bool:
        """Block until the writer has exited (True), or ``timeout`` passed
        (False). True at once when it was confirmed stopped."""
        if self.writer_stopped:
            return True
        if self._writer_exited is not None:
            return self._writer_exited.wait(timeout)
        if self._still_busy is None:
            return True
        # Seen in /proc (not labctl's child here): poll until it's gone.
        end = None if timeout is None else monotonic() + timeout
        while self._still_busy():
            if end is not None and monotonic() >= end:
                return False
            sleep(1.0)
        return True


class CardBusyError(CardWriteError):
    """Refused: a write labctl started on this card may still be running."""

    def __init__(
        self,
        message: str,
        writer_exited: Optional[threading.Event] = None,
        watch_dev: Optional[str] = None,
        still_busy=None,
    ):
        super().__init__(
            message,
            outcome=CardOutcome(Cause.BUSY, WriterState.ANOTHER),
            writer_exited=writer_exited,
            watch_dev=watch_dev,
            still_busy=still_busy,
        )


def _secs(seconds: float) -> str:
    """``90s``, ``1.5s``: whole seconds without a fraction."""
    return f"{seconds:g}s"


def flush_timeout(copied_bytes: int = 0) -> float:
    """The bound for a `sync`/`umount` that flushes ``copied_bytes``:
    SYNC_TIMEOUT_SECONDS, plus one second per MiB at the slowest rate a
    working card writes (the flash bound's rate)."""
    return SYNC_TIMEOUT_SECONDS + max(0, copied_bytes) / TIMEOUT_MIN_RATE


def default_flash_timeout(source_bytes: int, compressed: bool) -> int:
    """The overall bound for writing an image of ``source_bytes`` (the
    file's size; compressed images are assumed to expand
    COMPRESSION_ESTIMATE times), at least TIMEOUT_FLOOR_SECONDS."""
    expected = source_bytes * (COMPRESSION_ESTIMATE if compressed else 1)
    return max(
        TIMEOUT_FLOOR_SECONDS,
        TIMEOUT_BASE_SECONDS + int(expected // TIMEOUT_MIN_RATE),
    )


# -- busy cards (this process) -----------------------------------------------

_busy_lock = threading.Lock()
#: key (SDWire serial or block device) -> the operations holding it. A dd
#: writer reserves a card exclusively; bounded sync/umount only add
#: themselves (two reads of one card may unmount at once).
#: Each entry is [what, exit event, lasting]: ``lasting`` for a dd writer
#: and for a sync/umount that couldn't be confirmed stopped; a sync or
#: umount still within its bound is transient (it blocks a switch or a
#: write, not another read's mount).
_busy: dict[str, list[list]] = {}


def _mark_busy(keys, what: str, event: threading.Event, lasting: bool = True) -> None:
    with _busy_lock:
        for key in keys:
            if key:
                _busy.setdefault(key, []).append([what, event, lasting])


def _make_lasting(keys, event: threading.Event) -> None:
    """A transient hold that couldn't be confirmed stopped: from now on
    it blocks mounts too."""
    with _busy_lock:
        for key in keys:
            for entry in _busy.get(key, ()) if key else ():
                if entry[1] is event:
                    entry[2] = True


def _live(
    key: str, lasting_only: bool = False
) -> Optional[tuple[str, threading.Event]]:
    """The first operation still holding ``key`` (under _busy_lock)."""
    for what, event, lasting in _busy.get(key, ()):
        if not event.is_set() and (lasting or not lasting_only):
            return what, event
    return None


def _reserve(keys, what: str, event: threading.Event, exclusive: bool = True) -> None:
    """Mark the card busy. ``exclusive`` (a writer): raise CardBusyError
    instead if anything of this process still holds it, checked and
    marked in one step, so two writes can't both start on one card. Not
    exclusive (a bounded sync/umount): a transient hold."""
    with _busy_lock:
        if exclusive:
            for key in keys:
                held = _live(key) if key else None
                if held:
                    raise CardBusyError(
                        f"{held[0]} is still running: {BUSY_ADVICE}", held[1]
                    )
        for key in keys:
            if key:
                _busy.setdefault(key, []).append([what, event, exclusive])


def reserve_shared(keys, what: str, event: threading.Event) -> None:
    """A read's hold for as long as its partition is mounted: refused
    (CardBusyError) while a writer or an unconfirmed sync/umount holds
    the card, and shared with other reads, but it makes a writer's
    exclusive reservation refuse. Checked and taken in one step, so a
    mount and a write can't both start (#71). Release with
    :func:`release`."""
    with _busy_lock:
        for key in keys:
            held = _live(key, lasting_only=True) if key else None
            if held:
                raise CardBusyError(
                    f"{held[0]} is still running: {BUSY_ADVICE}", held[1]
                )
        for key in keys:
            if key:
                _busy.setdefault(key, []).append([what, event, False])


def release(keys, event: threading.Event) -> None:
    """End a hold taken with :func:`reserve_shared`."""
    _clear_busy(keys, event)
    event.set()


def _clear_busy(keys, event: threading.Event) -> None:
    with _busy_lock:
        for key in keys:
            entries = _busy.get(key) if key else None
            if entries is None:
                continue
            entries[:] = [e for e in entries if e[1] is not event]
            if not entries:
                del _busy[key]


def busy_reason(
    *keys: Optional[str], lasting_only: bool = False
) -> Optional[CardBusyError]:
    """A CardBusyError if a writer labctl couldn't stop is still running
    on one of these cards (by SDWire serial or block device): in this
    process, or any ``dd of=<block device>`` on the host. ``lasting_only``
    (before a read's mount): another read's sync/umount still within its
    bound doesn't count."""
    with _busy_lock:
        for key in keys:
            held = _live(key, lasting_only) if key else None
            if held:
                return CardBusyError(
                    f"{held[0]} is still running: {BUSY_ADVICE}", held[1]
                )
    for key in keys:
        if key and key.startswith("/dev/"):
            pids = dd_writers_on(key)
            if pids:
                return CardBusyError(
                    f"dd is still writing {key} (pid {', '.join(map(str, pids))}): "
                    f"{BUSY_ADVICE}",
                    watch_dev=key,
                )
    return None


#: host_mount's mount points (tempfile prefix): a partition labctl mounted.
MOUNT_PREFIX = "labctl-sdwire-"
MOUNTS_FILE = "/proc/self/mounts"


PROC_DIR = "/proc"


def _mount_tables():
    """(pid, mounts file) for this process (pid None) and every other
    labctl process. Services run with PrivateTmp (their own mount
    namespace), so a mount the MCP service left is in its table only;
    any user may read a process's cmdline and mounts."""
    yield None, MOUNTS_FILE
    try:
        names = os.listdir(PROC_DIR)
    except OSError:
        return
    me = os.getpid()
    for name in names:
        if not name.isdigit() or int(name) == me:
            continue
        try:
            with open(os.path.join(PROC_DIR, name, "cmdline"), "rb") as f:
                if b"labctl" not in f.read():
                    continue
        except OSError:
            continue
        yield int(name), os.path.join(PROC_DIR, name, "mounts")


def labctl_mounts_of(block_dev) -> list[tuple[str, Optional[int]]]:
    """(mount point, pid) where labctl, in this process's mount namespace
    (pid None) or another labctl process's, still has a partition of
    ``block_dev`` mounted: an unmount that didn't finish (#71)."""
    if not isinstance(block_dev, str) or not block_dev.startswith("/dev/"):
        return []
    base = os.path.realpath(block_dev)
    found: list[tuple[str, Optional[int]]] = []
    points: set[str] = set()
    for pid, table in _mount_tables():
        try:
            with open(table) as f:
                lines = f.read().splitlines()
        except OSError:
            continue
        for line in lines:
            fields = line.split()
            if len(fields) < 2:
                continue
            source = fields[0]
            point = fields[1].replace("\\040", " ")
            if point in points:
                continue
            if not os.path.basename(point).startswith(MOUNT_PREFIX):
                continue
            rest = source[len(base) :] if source.startswith(base) else None
            if rest is not None and (rest == "" or rest.lstrip("p").isdigit()):
                points.add(point)
                found.append((point, pid))
    return found


def mounted_refusal(block_dev) -> Optional[CardWriteError]:
    """A refusal while labctl still has a partition of the card mounted:
    switching or overwriting it then would corrupt it. Nothing is running
    that will end it (``writer_stopped`` True: no one waits for it); the
    partition has to be unmounted."""
    mounts = labctl_mounts_of(block_dev)
    if not mounts:
        return None
    where = ", ".join(
        point if pid is None else f"{point} (labctl process {pid})"
        for point, pid in mounts
    )
    point, pid = mounts[0]
    if pid is None:
        how = f"`sudo umount {point}`"
    else:
        # another mount namespace (a service's private /tmp)
        how = (
            f"`sudo nsenter -t {pid} -m umount {point}`, or restart that "
            "labctl service"
        )
    return CardWriteError(
        f"a partition of {block_dev} is still mounted at {where} (an unmount "
        f"that didn't finish): don't switch or pull the card; once nothing "
        f"uses it, unmount it ({how}) and run the command again",
        kind=BUSY,
    )


def dd_writers_on(block_dev: str) -> list[int]:
    """Pids of running ``dd`` processes with ``of=<block_dev>``.

    Reads /proc/<pid>/comm and cmdline, which any user may read for any
    process (unless /proc is mounted with hidepid, when root's processes
    don't show and this finds nothing). Only reads: never signals a pid it
    found here, so pid reuse can't make it hit another process.
    """
    want = f"of={block_dev}".encode()
    found = []
    try:
        names = os.listdir("/proc")
    except OSError:
        return found
    for name in names:
        if not name.isdigit():
            continue
        try:
            with open(f"/proc/{name}/comm", "rb") as f:
                if f.read().strip() != b"dd":
                    continue
            with open(f"/proc/{name}/cmdline", "rb") as f:
                args = f.read().split(b"\0")
        except OSError:
            continue
        if want in args:  # a zombie has an empty cmdline: not writing
            found.append(int(name))
    return found


# -- processes ---------------------------------------------------------------


def _signal(proc: subprocess.Popen, sig: int) -> bool:
    """Send ``sig`` to our child ``proc`` unless it has been reaped (an
    unreaped child's pid can't be reused). False if not permitted (sudo
    ran the command directly, as root)."""
    try:
        proc.send_signal(sig)  # polls first: no signal to a reaped pid
        return True
    except ProcessLookupError:
        return True
    except PermissionError:
        return False


def _close(fileobj) -> None:
    if fileobj is not None:
        try:
            fileobj.close()
        except OSError:
            pass


def _read_ready(fd: int) -> Optional[bytes]:
    """What a non-blocking fd has now: b"" at end of file, None if
    nothing yet."""
    try:
        return os.read(fd, 65536)
    except BlockingIOError:
        return None
    except OSError:
        return b""


_PROGRESS = re.compile(rb"^\s*(\d+) ")


class _ProgressParser:
    """dd's ``status=progress`` lines on stderr, ``N bytes (...) copied, ...``,
    separated by ``\\r``; also the final summary. Keeps the last count and
    the last few lines of other text (dd's error message)."""

    def __init__(self) -> None:
        self.bytes = 0
        self.seen = False  # dd printed a count or its records summary
        self._partial = b""
        self.tail: list[str] = []

    def feed(self, data: bytes) -> bool:
        """Parse ``data``; True if the count went up."""
        before = self.bytes
        parts = re.split(rb"[\r\n]", self._partial + data)
        self._partial = parts.pop()
        for line in parts:
            self._line(line)
        return self.bytes > before

    def finish(self) -> None:
        if self._partial:
            self._line(self._partial)
            self._partial = b""

    def _line(self, line: bytes) -> None:
        m = _PROGRESS.match(line)
        if m:
            self.seen = True
            self.bytes = max(self.bytes, int(m.group(1)))
        elif b"records in" in line or b"records out" in line:
            self.seen = True
        elif line.strip():
            self.tail = (self.tail + [line.decode("utf-8", "replace").strip()])[-5:]

    def error_text(self) -> str:
        return "; ".join(self.tail)


#: sudo's messages when it doesn't run the command (sudo -n, no rule).
_SUDO_REFUSALS = (
    "a password is required",
    "a terminal is required",
    "is not allowed to execute",
    "is not in the sudoers file",
    "may not run sudo",
    "command not found",
    "no tty present",
)


class _Writer:
    """The processes of one write: ``sudo dd`` and an optional decompressor."""

    def __init__(self, block_dev: str, keys: tuple):
        self.block_dev = block_dev
        self.keys = keys
        self.dd: Optional[subprocess.Popen] = None
        self.decomp: Optional[subprocess.Popen] = None
        self.progress = _ProgressParser()
        self.decomp_err = b""
        self.signal_refused = False
        # The card is busy (in this process) from the first spawn until the
        # writer is confirmed gone; the reaper sets it if the caller can't.
        self.what = f"dd writing {block_dev}"
        self.exited = threading.Event()
        self.reaping = False
        self.reserved = False

    def reserve(self) -> None:
        """Take the card (CardBusyError if another write holds it). Called
        inside write_image's try, so an interrupt can't leave it marked."""
        _reserve(self.keys, self.what, self.exited)
        self.reserved = True

    def done(self) -> None:
        """Confirmed gone: the card is free."""
        _clear_busy(self.keys, self.exited)
        self.exited.set()

    # Both are spawned in their own session: no controlling terminal, so
    # sudo allocates no pty (one process fewer between labctl and dd), and
    # a Ctrl-C at the terminal reaches only labctl, which stops them.

    def start_decompressor(self, argv: list[str], source_fd: int) -> int:
        self.decomp = subprocess.Popen(
            argv,
            stdin=source_fd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        for f in (self.decomp.stdout, self.decomp.stderr):
            os.set_blocking(f.fileno(), False)
        return self.decomp.stdout.fileno()

    def start_dd(self, block_size: str) -> None:
        # oflag=sync: each block is on the card when its write returns, so
        # status=progress reports what the card has taken, and the write
        # ends flushed (no `sync` needed). iflag=fullblock: a pipe returns
        # short reads; without it every write would be one pipe's worth.
        self.dd = subprocess.Popen(
            [
                "sudo",
                "-n",
                "dd",
                f"of={self.block_dev}",
                f"bs={block_size}",
                "iflag=fullblock",
                "oflag=sync",
                "conv=fsync",
                "status=progress",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            start_new_session=True,
            env={**os.environ, "LC_ALL": "C"},
        )
        for f in (self.dd.stdin, self.dd.stderr):
            os.set_blocking(f.fileno(), False)

    def drain(self) -> bool:
        """Read what dd and the decompressor wrote to stderr (so neither
        blocks on a full pipe). True if dd's count went up."""
        moved = False
        if self.dd is not None and self.dd.stderr and not self.dd.stderr.closed:
            while True:
                data = _read_ready(self.dd.stderr.fileno())
                if not data:
                    if data == b"":
                        _close(self.dd.stderr)
                    break
                moved |= self.progress.feed(data)
        if self.decomp is not None and not self.decomp.stderr.closed:
            data = _read_ready(self.decomp.stderr.fileno())
            if data:
                self.decomp_err = (self.decomp_err + data)[-2000:]
            elif data == b"":
                _close(self.decomp.stderr)
        return moved

    def drain_to_eof(self, limit: float = 2.0) -> None:
        """After dd has exited: read the rest of its stderr (its error
        message, the final count), for at most ``limit`` seconds."""
        end = monotonic() + limit
        while self.dd.stderr and not self.dd.stderr.closed:
            self.drain()
            if monotonic() >= end:
                break
            sleep(0.02)

    def dd_never_ran(self) -> bool:
        """Provably wrote nothing: dd wasn't started, or sudo refused to run
        it (sudo's message, and none of dd's output). A dd killed in its
        first write prints nothing either, so silence alone isn't enough."""
        if self.dd is None:
            return True
        # Only sudo's refusals: sudo also prints warnings ("unable to
        # resolve host", "setrlimit") and then runs dd all the same.
        return not self.progress.seen and any(
            line.startswith("sudo:") and any(r in line for r in _SUDO_REFUSALS)
            for line in self.progress.tail
        )

    def dd_exited(self) -> bool:
        return self.dd is None or self.dd.poll() is not None

    def stop(self, grace: float) -> bool:
        """Stop and reap everything; True if dd is confirmed to have exited
        (sudo reaped and no dd left writing the card)."""
        if self.decomp is not None:
            # Our own unprivileged child: nothing to save, kill it outright.
            _signal(self.decomp, signal.SIGKILL)
            _close(self.decomp.stdout)
        if self.dd is not None:
            _close(self.dd.stdin)  # end of input: dd stops at its next read
            if not _signal(self.dd, signal.SIGTERM):
                self.signal_refused = True
        deadline = monotonic() + grace
        next_signal = monotonic() + RESIGNAL_SECONDS
        while True:
            self.drain()
            done = self.dd_exited() and (
                self.decomp is None or self.decomp.poll() is not None
            )
            now = monotonic()
            if done or now >= deadline:
                break
            if now >= next_signal and self.dd is not None:
                _signal(self.dd, signal.SIGTERM)
                next_signal = now + RESIGNAL_SECONDS
            sleep(min(_TICK, max(0.0, deadline - now)))
        self.drain()
        return self.confirmed_stopped()

    def confirmed_stopped(self) -> bool:
        if not self.dd_exited():
            return False
        self.progress.finish()
        return not dd_writers_on(self.block_dev)

    def reap_in_background(self) -> threading.Event:
        """Keep stopping and waiting for the writer after the caller has
        given up waiting; the card stays busy until it exits."""
        if self.reaping:
            return self.exited
        self.reaping = True
        what = self.what
        event = self.exited

        def run() -> None:
            # Each pass is guarded: an error is logged and the next pass
            # tries again, so the card is marked free only once the writer
            # is confirmed gone, and is never left busy for good by a bug.
            last = monotonic()
            while True:
                try:
                    if self.confirmed_stopped() and (
                        self.decomp is None or self.decomp.poll() is not None
                    ):
                        break
                    self.drain()
                    if self.decomp is not None and self.decomp.poll() is None:
                        _signal(self.decomp, signal.SIGKILL)
                    if monotonic() - last >= REAPER_RESIGNAL_SECONDS:
                        if self.dd is not None:
                            _signal(self.dd, signal.SIGTERM)
                        last = monotonic()
                except Exception:
                    logger.exception(
                        "Reaper for %s on %s: check failed; retrying",
                        what,
                        self.block_dev,
                    )
                sleep(1.0)
            for f in (
                getattr(self.dd, "stderr", None),
                getattr(self.decomp, "stdout", None),
                getattr(self.decomp, "stderr", None),
            ):
                _close(f)
            logger.warning(
                "%s on %s has exited; the card is no longer being written",
                what,
                self.block_dev,
            )
            self.done()

        threading.Thread(target=run, daemon=True, name=f"card-reaper-{what}").start()
        return event


def write_image(
    *,
    block_dev: str,
    block_size: str,
    source_fd: int,
    decompressor: Optional[list[str]],
    timeout: float,
    stall_timeout: float,
    busy_keys: tuple = (),
) -> int:
    """Write ``source_fd`` (decompressed by ``decompressor`` if given, e.g.
    ``["xz", "-dc"]``) to ``block_dev`` with ``sudo dd``.

    Returns the bytes dd reports written. Raises :class:`CardWriteError`
    when it fails, takes longer than ``timeout`` seconds overall, or
    takes no data for ``stall_timeout`` seconds; dd and the decompressor
    are stopped and reaped first (``writer_stopped`` says whether that
    could be confirmed). Any other exception, KeyboardInterrupt included,
    stops them the same way and is reported as ``interrupted``.
    """
    tool = os.path.basename(decompressor[0]) if decompressor else None
    fed = 0
    start = monotonic()
    deadline = start + timeout
    last_progress = start
    reason = None  # (kind, text) when we stop it
    if stopping:
        raise CardWriteError(
            f"Flash refused: {stopping}; nothing was written to the card",
            outcome=CardOutcome(Cause.INTERRUPTED, WriterState.NEVER_RAN),
        )
    w = _Writer(block_dev, (block_dev, *busy_keys))
    try:
        w.reserve()
        src = w.start_decompressor(decompressor, source_fd) if decompressor else None
        w.start_dd(block_size)
        dd_in = w.dd.stdin.fileno()
        buf = b""
        src_eof = False
        while not w.dd_exited():
            now = monotonic()
            if stopping:
                reason = (INTERRUPTED, f"interrupted ({stopping})")
                break
            if now >= deadline:
                reason = (TIMED_OUT, f"timed out after {_secs(timeout)}")
                break
            if now - last_progress >= stall_timeout:
                waiting = "from " + tool if (tool and not buf and not src_eof) else ""
                reason = (
                    STALLED,
                    f"stalled (no progress for {_secs(stall_timeout)}"
                    + (f"; no data {waiting})" if waiting else ")"),
                )
                break
            if not buf and not src_eof and src is None:
                buf = os.read(source_fd, _CHUNK)  # a regular file: never waits
                src_eof = not buf
            if src_eof and not buf and not w.dd.stdin.closed:
                if w.decomp is not None and _decomp_failed(w):
                    reason = (FAILED, f"failed ({tool} couldn't decompress the image)")
                    break
                _close(w.dd.stdin)  # the whole image: dd finishes and exits
            poller = select.poll()
            if w.dd.stderr and not w.dd.stderr.closed:
                poller.register(w.dd.stderr.fileno(), select.POLLIN)
            if w.decomp is not None and not w.decomp.stderr.closed:
                poller.register(w.decomp.stderr.fileno(), select.POLLIN)
            if buf and not w.dd.stdin.closed:
                poller.register(dd_in, select.POLLOUT)
            elif src is not None and not src_eof:
                poller.register(src, select.POLLIN)
            wait = min(_TICK, deadline - now, last_progress + stall_timeout - now)
            poller.poll(max(0, int(wait * 1000)))
            if w.drain():
                last_progress = monotonic()
            if src is not None and not buf and not src_eof:
                data = _read_ready(src)
                if data is not None:
                    buf, src_eof = data, not data
            if buf and not w.dd.stdin.closed:
                try:
                    n = os.write(dd_in, buf)
                except BlockingIOError:
                    n = 0
                except BrokenPipeError:
                    _close(w.dd.stdin)  # dd is gone; its exit status says why
                    n = 0
                if n:
                    buf = buf[n:]
                    fed += n
                    last_progress = monotonic()
        if reason is None:
            # dd exited on its own: finished, or failed.
            w.dd.wait()
            w.drain_to_eof()
            w.progress.finish()
            if w.dd.returncode != 0:
                detail = w.progress.error_text() or f"exit status {w.dd.returncode}"
                reason = (FAILED, f"failed (dd: {detail})")
            elif buf or not src_eof or (w.progress.bytes and w.progress.bytes != fed):
                # dd ended without error before taking (or writing) all of it
                reason = (
                    FAILED,
                    "failed (dd exited before the whole image was written)",
                )
            elif w.decomp is not None and _decomp_failed(w):
                reason = (FAILED, f"failed ({tool} couldn't decompress the image)")
    except Exception as exc:
        if not w.reserved:
            raise  # refused (CardBusyError): nothing was started
        raise _finish(w, (FAILED, _failed(exc)), fed) from exc
    except BaseException as exc:
        if not w.reserved:
            # Interrupted while taking the card: nothing was started; drop
            # the mark if it was made just before the flag.
            _clear_busy(w.keys, w.exited)
            raise
        # KeyboardInterrupt, SystemExit: stop the writer, then let it go on
        # (callers record "interrupted"), carrying what became of the card.
        exc.card_write_error = _finish(w, (INTERRUPTED, _failed(exc)), fed)
        logger.warning("%s", exc.card_write_error)
        raise
    if reason is not None:
        raise _finish(w, reason, fed)
    try:
        if w.decomp is not None:
            w.decomp.wait()
            _close(w.decomp.stdout)
            _close(w.decomp.stderr)
    finally:
        w.done()  # dd exited by itself and nothing writes the card
    return w.progress.bytes or fed


def _failed(exc: BaseException) -> str:
    detail = f": {exc}" if str(exc) else ""
    verb = "failed" if isinstance(exc, Exception) else "interrupted"
    return f"{verb} ({type(exc).__name__}{detail})"


def _decomp_failed(w: _Writer) -> bool:
    """The decompressor has ended its output: did it fail? It exits right
    after; one that doesn't within a few seconds counts as failed."""
    try:
        return w.decomp.wait(timeout=5) != 0
    except subprocess.TimeoutExpired:
        return True


def _finish(w: _Writer, reason: tuple, fed: int) -> CardWriteError:
    """Stop the writer for ``reason``; the CardWriteError that says what
    happened to it. A second interrupt while it waits doesn't skip the
    report: the background reaper then takes over."""
    kind, text = reason
    stopped = False
    cut_short = False
    try:
        stopped = w.stop(KILL_GRACE_SECONDS)
    except BaseException:
        cut_short = True
        logger.warning("Stopping dd on %s was interrupted", w.block_dev)
    finally:
        # What dd reported, read before a reaper thread can touch it.
        # Only dd's own count: what labctl fed it runs ahead of the card
        # by up to a block plus the pipe, and dd killed in its first write
        # (the #71 case) printed none.
        written, seen = w.progress.bytes, w.progress.seen
        never_ran = stopped and w.dd_never_ran()
        # Decided first, whatever interrupts what follows: free the card
        # only if the writer is confirmed gone, else hand it to the reaper.
        if stopped:
            w.done()
        else:
            w.reap_in_background()
    amount = (
        f"after {written} bytes"
        if seen
        else "before reporting any count (it may have written part of a block)"
    )
    event = None
    if never_ran:
        message = f"Flash {text}; nothing was written to the card"
        written = 0
        state = WriterState.NEVER_RAN
    elif stopped:
        state = WriterState.STOPPED
        joint = "; " if kind == FAILED else ", and was stopped: "
        message = f"Flash {text}{joint}dd has exited {amount}; the card is incomplete"
        if kind == FAILED and w.decomp_err:
            message += f" ({w.decomp_err.decode('utf-8', 'replace').strip()})"
    else:
        state = WriterState.UNCONFIRMED
        how = (
            " (sudo ran dd directly, so labctl can't signal it)"
            if w.signal_refused
            else ""
        )
        waited = (
            "stopping it was interrupted"
            if cut_short
            else f"after {_secs(KILL_GRACE_SECONDS)}"
        )
        message = (
            f"Flash {text}; dd was told to stop but could not be confirmed "
            f"stopped ({waited}){how}: {BUSY_ADVICE}"
        )
        event = w.exited
    return CardWriteError(
        message,
        outcome=CardOutcome(Cause(kind), state, written, stop_cut_short=cut_short),
        writer_exited=event,
    )


def run_root_bounded(
    argv: list[str],
    *,
    timeout: float,
    what: str,
    busy_keys: tuple = (),
    text: bool = True,
    env: Optional[dict] = None,
    hold_while_running: bool = True,
) -> subprocess.CompletedProcess:
    """Run ``argv`` (``["sudo", "-n", ...]``) for at most ``timeout`` seconds.

    On a timeout it is stopped as dd is (SIGTERM to sudo, relayed; never
    SIGKILL) and :class:`CardWriteError` is raised: ``timed_out`` if it
    exited within the grace period, else with ``writer_stopped`` False and
    the card marked busy until it exits. Output is captured (``text`` or
    bytes); the exit status is the caller's to check.
    ``hold_while_running`` False (a short read-only probe): the card is
    marked busy only if the command can't be confirmed stopped, so a
    probe doesn't make concurrent checks think a write is on the card.
    """
    if argv[:2] != ["sudo", "-n"]:
        raise ValueError("run_root_bounded runs `sudo -n ...`")
    # The card is busy (in this process) from the spawn until it has
    # exited: the /proc check sees only dd, not sync or umount.
    event = threading.Event()
    if hold_while_running:
        _reserve(busy_keys, what, event, exclusive=False)
    try:
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
            text=text,
            env=env,
        )
    except BaseException:
        _clear_busy(busy_keys, event)
        event.set()
        raise
    try:
        out, err = proc.communicate(timeout=timeout)
        _clear_busy(busy_keys, event)
        event.set()
        return subprocess.CompletedProcess(proc.args, proc.returncode, out, err)
    except BaseException as exc:
        stopped = False
        again = None  # a second Ctrl-C/SIGTERM while waiting for it to stop
        try:
            _signal(proc, signal.SIGTERM)
            deadline = monotonic() + KILL_GRACE_SECONDS
            while proc.poll() is None and monotonic() < deadline:
                try:
                    proc.communicate(timeout=RESIGNAL_SECONDS)
                except subprocess.TimeoutExpired:
                    _signal(proc, signal.SIGTERM)
            stopped = proc.poll() is not None
        except BaseException as second:
            # Don't lose the report: the reaper takes over, and the card's
            # state rides on this interrupt (as in _finish).
            again = second
            stopped = proc.poll() is not None
        finally:
            if stopped:
                message = f"{what} {_why(exc, timeout)}; it was stopped"
                _clear_busy(busy_keys, event)
                event.set()
            else:
                if hold_while_running:
                    _make_lasting(busy_keys, event)  # now blocks mounts too
                else:
                    _mark_busy(busy_keys, what, event)  # held until it exits
                waited = (
                    "(stopping it was interrupted)"
                    if again is not None
                    else f"{_secs(KILL_GRACE_SECONDS)} after it was told to stop"
                )
                message = (
                    f"{what} {_why(exc, timeout)}, and could not be confirmed "
                    f"stopped {waited}: {BUSY_ADVICE}"
                )

                def reap() -> None:
                    last = monotonic()
                    while True:
                        try:
                            proc.communicate(timeout=1.0)
                            break
                        except subprocess.TimeoutExpired:
                            if monotonic() - last >= REAPER_RESIGNAL_SECONDS:
                                _signal(proc, signal.SIGTERM)
                                last = monotonic()
                        except Exception:
                            logger.exception("Reaper for %s: retrying", what)
                            if proc.poll() is not None:
                                break
                            sleep(1.0)
                    _clear_busy(busy_keys, event)
                    event.set()

                threading.Thread(target=reap, daemon=True).start()
        if isinstance(exc, subprocess.TimeoutExpired):
            kind = TIMED_OUT
        elif isinstance(exc, Exception):
            kind = FAILED
        else:
            kind = INTERRUPTED
        err = CardWriteError(
            message,
            outcome=CardOutcome(
                kind,
                WriterState.STOPPED if stopped else WriterState.UNCONFIRMED,
                stop_cut_short=again is not None,
            ),
            writer_exited=None if stopped else event,
        )
        if again is not None:
            again.card_write_error = err
            if isinstance(again, Exception):
                raise err from again
            raise again
        if kind == INTERRUPTED:
            # Ctrl-C, SystemExit: stopped as above, then let it go on, as
            # write_image does, carrying what became of the card.
            exc.card_write_error = err
            raise
        raise err from exc


def _why(exc: BaseException, timeout: float) -> str:
    if isinstance(exc, subprocess.TimeoutExpired):
        return f"didn't finish in {_secs(timeout)}"
    if isinstance(exc, Exception):
        return _failed(exc)  # "failed (OSError: ...)"
    return f"was interrupted ({type(exc).__name__})"
