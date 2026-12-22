"""
The boot tests of one server process, running and just ended (#137, D030).

:func:`labctl.serial.boot_test.run_boot_test` makes the runs. A
:class:`BootTest` is the handle on one such test: its runs so far, for a
caller that polls; a request to stop; and the boards it keeps to itself
while it runs. Tests aren't stored: with an output directory their
``results.jsonl`` is what outlives the server.
"""

import secrets
import threading
import time
from collections import OrderedDict
from datetime import datetime
from typing import Any, Callable, Iterable, Optional

from labctl.core import timeutil
from labctl.serial.boot_test import FAILED_CYCLES

#: Ended tests kept for boot_test_status, per process.
KEPT_ENDED = 50

RUNNING = "running"
FINISHED = "finished"  # every run made, or stop_on_failure ended it
STOPPED = "stopped"  # before all its runs: the claim was lost, or asked to
FAILED = "failed"  # an error outside the runs, e.g. the deploy


class BoardBusyError(RuntimeError):
    """A board of the new test is in use by ``test``."""

    def __init__(self, test: "BootTest"):
        super().__init__(f"boot test {test.id} is running on '{test.sbc_name}'")
        self.test = test


class OutputDirBusyError(RuntimeError):
    """Another running test writes its results to the same directory."""


class BootTest:
    """One test. ``boards`` are the IDs of the board under test and of
    those sharing its hardware (names can change meanwhile).

    ``safe`` is set while the server may exit without leaving the board
    off: not from the start of a deploy or a power cycle until the board
    is switched on again."""

    def __init__(
        self,
        *,
        sbc_name: str,
        sbc_id: int,
        boards: Iterable[int],
        runs: int,
        owner: Any,
        output_dir: Optional[str] = None,
        output_key: Optional[tuple] = None,  # its device and inode
        background: bool = False,
    ):
        self.id = f"bt-{secrets.token_hex(4)}"
        self.sbc_name = sbc_name
        self.sbc_id = sbc_id
        self.boards = frozenset(boards) | {sbc_id}
        self.runs_requested = runs
        self.owner = owner
        self.output_dir = output_dir
        self.output_key = output_key
        self.background = background
        self.started_at: datetime = timeutil.now()
        self.ended_at: Optional[datetime] = None
        self.status = RUNNING
        self.stopped_early = False
        self.stopped_reason: Optional[str] = None
        self.error: Optional[str] = None
        self.summary: Optional[str] = None
        self._runs: list[dict] = []
        self._stop_reason: Optional[str] = None
        self._tests: Optional["BootTests"] = None
        self.safe = threading.Event()
        self.safe.set()
        # The deploy switched the board off; the first run switches it on.
        # So may a power cycle that failed: the next one makes up for it.
        self._owes_power_on = False
        self._failed_cycles = 0  # in a row
        self._changed = threading.Condition()

    @property
    def running(self) -> bool:
        return self.status == RUNNING

    # -- the test's side -----------------------------------------------------

    def record_run(self, run: Any) -> None:
        """``run`` (a BootRunResult) has ended."""
        if not self._owes_power_on:
            self.safe.set()  # also after a run refused before its cycle
        with self._changed:
            self._runs.append(run.to_dict())
            self._changed.notify_all()

    def stop_reason(self) -> Optional[str]:
        """Why the next run mustn't start, if a stop was asked for."""
        return self._stop_reason or (self._tests.stopping if self._tests else None)

    def may_not_go_on(self, check: Callable[[], Optional[str]]) -> Optional[str]:
        """Asked right before the deploy and each power cycle: why not to
        do it (a stop was asked for, or ``check()``, the claim), or None.
        While the board is off, after the deploy or a failed power cycle, a
        stop waits for the run that switches it on again."""
        # Before looking for a stop, so that a server about to exit either
        # is seen here or sees this.
        self.safe.clear()
        reason = self.due_stop() or check()
        if reason:
            self.safe.set()
        return reason

    def due_stop(self) -> Optional[str]:
        """The stop asked for, unless the board must be switched on first."""
        return None if self._owes_power_on else self.stop_reason()

    def deployed(self) -> None:
        self._owes_power_on = True

    def cycle_over(self) -> None:
        """The board is switched on."""
        self._owes_power_on = False
        self._failed_cycles = 0
        self.safe.set()

    def cycle_failed(self, may_be_off: bool) -> None:
        """``may_be_off``: this one may have switched the board off (it may
        have been off before). After FAILED_CYCLES in a row nothing waits
        for it any longer."""
        self._failed_cycles += 1
        self._owes_power_on = (
            self._owes_power_on or may_be_off
        ) and self._failed_cycles < FAILED_CYCLES
        if not self._owes_power_on:
            self.safe.set()

    def end(self, result: Any = None, *, summary: str, error: str = "") -> None:
        """The test is over: ``result`` is its BootTestResult, or
        ``error`` says what kept it from having one."""
        self.safe.set()
        with self._changed:
            self.ended_at = timeutil.now()  # first: BootTests.add sorts by it
            if result is not None:
                self.stopped_early = result.stopped_early
                self.stopped_reason = result.stopped_reason
                self.status = STOPPED if result.stopped_reason else FINISHED
            else:
                self.error = error
                self.status = FAILED
            self.summary = summary
            self._changed.notify_all()

    # -- everyone else's -----------------------------------------------------

    def request_stop(self, reason: str) -> None:
        """Start no further run. The one in progress goes on to its end."""
        with self._changed:
            if self._stop_reason is None:
                self._stop_reason = reason

    def wait(self, after_run: int, seconds: float) -> None:
        """Until a run after ``after_run`` has ended, or the test has, for
        at most ``seconds``. A server about to exit isn't held up: its
        signal handler can't notify, so that is looked at every 0.25 s."""
        end = time.monotonic() + seconds
        with self._changed:
            while self.running and len(self._runs) <= after_run:
                left = end - time.monotonic()
                if left <= 0 or (self._tests and self._tests.stopping):
                    return
                self._changed.wait(min(left, 0.25))

    def to_dict(self, after_run: int = 0) -> dict:
        with self._changed:
            passed = sum(1 for r in self._runs if r["passed"])
            info = {
                "test_id": self.id,
                "status": self.status,
                "sbc_name": self.sbc_name,
                "background": self.background,
                "runs_requested": self.runs_requested,
                "runs_attempted": len(self._runs),
                "passed": passed,
                "failed": len(self._runs) - passed,
                "stopped_early": self.stopped_early,
                "stopped_reason": self.stopped_reason,
                "stop_requested": self._stop_reason is not None,
                "error": self.error,
                "output_dir": self.output_dir,
                "started_at": timeutil.iso(self.started_at),
                "ended_at": timeutil.iso(self.ended_at),
                "runs": [r for r in self._runs if r["run"] > after_run],
            }
            if self.summary is not None:
                info["summary"] = self.summary
            return info


class BootTests:
    """This process's tests: those running, each with its boards to
    itself, and the last ones that ended."""

    def __init__(self) -> None:
        #: Set when the server is about to exit: why no test goes on. A
        #: plain attribute, as a signal handler sets it.
        self.stopping: Optional[str] = None
        self._lock = threading.Lock()
        self._all: OrderedDict[str, BootTest] = OrderedDict()

    def add(self, test: BootTest) -> None:
        """Raises BoardBusyError if a running test is on this board or one
        sharing its hardware (a third board that shares some with each of
        the two is in neither's way), and OutputDirBusyError."""
        with self._lock:
            for other in self._all.values():
                if not other.running:
                    continue
                if test.sbc_id in other.boards or other.sbc_id in test.boards:
                    raise BoardBusyError(other)
                if test.output_key and test.output_key == other.output_key:
                    raise OutputDirBusyError(
                        "another running boot test writes to this output_dir"
                    )
            test._tests = self
            self._all[test.id] = test
            ended = [t for t in self._all.values() if not t.running]
            ended.sort(key=lambda t: t.ended_at)
            for old in ended[: max(0, len(ended) - KEPT_ENDED)]:
                del self._all[old.id]

    def get(self, test_id: str) -> Optional[BootTest]:
        with self._lock:
            return self._all.get(test_id)

    def all(self) -> list[BootTest]:
        with self._lock:
            return list(self._all.values())

    def running_on(self, sbc_id: int) -> Optional[BootTest]:
        """The running test that has this board to itself."""
        for test in self.all():
            if test.running and sbc_id in test.boards:
                return test
        return None

    def unsafe(self) -> list[BootTest]:
        """The tests that would leave a board off if the server exited now.
        Takes no lock (a signal handler asks)."""
        return [
            t for t in list(self._all.values()) if t.running and not t.safe.is_set()
        ]

    def wait_safe(self) -> None:
        for test in self.unsafe():
            test.safe.wait()
