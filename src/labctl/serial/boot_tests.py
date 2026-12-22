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
from collections import OrderedDict
from datetime import datetime
from typing import Any, Iterable, Optional

from labctl.core import timeutil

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


class BootTest:
    """One test. ``boards`` are the board under test and those sharing the
    hardware it switches."""

    def __init__(
        self,
        *,
        sbc_name: str,
        boards: Iterable[str],
        runs: int,
        owner: Any,
        output_dir: Optional[str] = None,
        background: bool = False,
    ):
        self.id = f"bt-{secrets.token_hex(4)}"
        self.sbc_name = sbc_name
        self.boards = frozenset(boards) | {sbc_name}
        self.runs_requested = runs
        self.owner = owner
        self.output_dir = output_dir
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
        self._changed = threading.Condition()

    @property
    def running(self) -> bool:
        return self.status == RUNNING

    # -- the test's side -----------------------------------------------------

    def record_run(self, run: Any) -> None:
        """``run`` (a BootRunResult) has ended."""
        with self._changed:
            self._runs.append(run.to_dict())
            self._changed.notify_all()

    def stop_reason(self) -> Optional[str]:
        """Why the next run mustn't start, if a stop was asked for."""
        return self._stop_reason

    def end(self, result: Any = None, *, summary: str, error: str = "") -> None:
        """The test is over: ``result`` is its BootTestResult, or
        ``error`` says what kept it from having one."""
        with self._changed:
            if result is not None:
                self.stopped_early = result.stopped_early
                self.stopped_reason = result.stopped_reason
                self.status = STOPPED if result.stopped_reason else FINISHED
            else:
                self.error = error
                self.status = FAILED
            self.summary = summary
            self.ended_at = timeutil.now()
            self._changed.notify_all()

    # -- everyone else's -----------------------------------------------------

    def request_stop(self, reason: str) -> None:
        """Start no further run. The one in progress goes on to its end."""
        with self._changed:
            if self._stop_reason is None:
                self._stop_reason = reason

    def wait(self, after_run: int, seconds: float) -> None:
        """Until a run after ``after_run`` has ended, or the test has, for
        at most ``seconds``."""
        with self._changed:
            self._changed.wait_for(
                lambda: not self.running or len(self._runs) > after_run, seconds
            )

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
        self._lock = threading.Lock()
        self._all: OrderedDict[str, BootTest] = OrderedDict()

    def add(self, test: BootTest) -> None:
        """Raises BoardBusyError if a running test has one of its boards."""
        with self._lock:
            for other in self._all.values():
                if other.running and other.boards & test.boards:
                    raise BoardBusyError(other)
            self._all[test.id] = test
            ended = [i for i, t in self._all.items() if not t.running]
            for old in ended[: max(0, len(ended) - KEPT_ENDED)]:
                del self._all[old]

    def get(self, test_id: str) -> Optional[BootTest]:
        with self._lock:
            return self._all.get(test_id)

    def all(self) -> list[BootTest]:
        with self._lock:
            return list(self._all.values())

    def running_on(self, sbc_name: str) -> Optional[BootTest]:
        """The running test that has ``sbc_name`` to itself."""
        for test in self.all():
            if test.running and sbc_name in test.boards:
                return test
        return None
