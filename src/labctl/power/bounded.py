"""
Run one coroutine from synchronous code, for a bounded time (#104, D024).

``asyncio.run(coro)`` has no time limit, can't be used where an event loop
is already running, and with ``wait_for`` around the coroutine can still
hang: closing the loop waits for its executor threads (a name lookup, say).
:func:`run_bounded` runs the attempt on its own thread and event loop:

- the coroutine is cancelled after ``seconds``, which runs its cleanup;
- the caller waits at most ``GRACE_SECONDS`` more for that cleanup, then
  returns whatever the thread is doing.

Normally the thread has ended when the call returns. One stuck in something
cancellation can't interrupt (blocking code) is left behind: a daemon
thread, so it doesn't by itself keep the process from exiting, that ends
when the blocking call returns. At most ``MAX_STUCK`` are left per ``key``
(a device); after that calls are refused until one ends. A name lookup runs
on one of asyncio's own executor threads, which Python does wait for at
exit; it lasts as long as the system resolver's timeout.
"""

import asyncio
import logging
import threading
import time
from typing import Any, Awaitable, Callable, Optional

logger = logging.getLogger(__name__)

#: How long the caller waits, after the time limit, for cleanup to finish.
GRACE_SECONDS = 2.0
#: Stuck threads left behind per key before calls for it are refused.
MAX_STUCK = 3

_stuck: dict[str, list[threading.Thread]] = {}
_stuck_lock = threading.Lock()


class AttemptTimeout(TimeoutError):
    """The attempt didn't finish within its time limit. ``stuck``: nor did
    its thread, which was left behind."""

    def __init__(self, seconds: float, stuck: bool = False):
        super().__init__(f"timed out after {seconds:.1f} s")
        self.seconds = seconds
        self.stuck = stuck


class _Attempt:
    def __init__(self, factory: Callable[[], Awaitable[Any]], seconds: float):
        self.factory = factory
        self.seconds = seconds
        # (result, None) or (None, error), set on the loop, before it closes.
        self.outcome: Optional[tuple[Any, Optional[BaseException]]] = None
        self._lock = threading.Lock()
        self._wake = threading.Event()  # ended, or cancelled
        self._cancelled = False
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._task: Optional[asyncio.Task] = None

    def main(self) -> None:
        """The thread's target."""
        try:
            asyncio.run(self._bounded())
        except BaseException as e:  # noqa: BLE001 - raised in the caller
            if self.outcome is None:
                self.outcome = (None, e)
        finally:
            self._wake.set()

    def wait(self, thread: threading.Thread) -> None:
        """Wait for the thread to end: until GRACE_SECONDS past the limit,
        or past cancel()."""
        end = time.monotonic() + self.seconds + GRACE_SECONDS
        self._wake.wait(self.seconds + GRACE_SECONDS)
        if self._cancelled:
            end = min(end, time.monotonic() + GRACE_SECONDS)
        thread.join(max(0.0, end - time.monotonic()))

    async def _bounded(self) -> None:
        with self._lock:
            if self._cancelled:
                self.outcome = (None, asyncio.CancelledError())
                return
            self._loop = asyncio.get_running_loop()
            self._task = asyncio.current_task()
        started = time.monotonic()
        try:
            result = await asyncio.wait_for(self.factory(), self.seconds)
        except Exception as e:  # noqa: BLE001 - raised in the caller
            # Past the limit, whatever came out is the cancellation's doing.
            # (wait_for's own TimeoutError can't be told from the device's
            # by type, so by time.)
            if time.monotonic() - started >= self.seconds - 0.01:
                timeout = AttemptTimeout(self.seconds)
                timeout.__cause__ = e
                self.outcome = (None, timeout)
            else:
                self.outcome = (None, e)
        else:
            self.outcome = (result, None)

    def cancel(self) -> None:
        with self._lock:
            self._cancelled = True
            self._wake.set()
            if self._loop is None or self._task is None:
                return
            try:
                self._loop.call_soon_threadsafe(self._task.cancel)
            except RuntimeError:  # the loop has closed: nothing to cancel
                pass


def _check_stuck(key: str) -> None:
    """Forget the threads that have ended; refuse past MAX_STUCK."""
    with _stuck_lock:
        alive = [t for t in _stuck.get(key, []) if t.is_alive()]
        if alive:
            _stuck[key] = alive
        else:
            _stuck.pop(key, None)
    if len(alive) >= MAX_STUCK:
        raise RuntimeError(
            f"{len(alive)} earlier calls to {key} are still stuck; not "
            "starting another until one ends"
        )


def run_bounded(
    factory: Callable[[], Awaitable[Any]],
    seconds: float,
    *,
    key: str,
    on_start: Optional[Callable[[Callable[[], None]], None]] = None,
) -> Any:
    """Run ``factory()``'s coroutine and return its result, or raise its
    error. Returns within ``seconds + GRACE_SECONDS``. Works with or
    without a running event loop (which it blocks, as any sync call does).
    ``on_start`` is given a function that cancels the attempt early, from
    any thread; the call then raises a ConnectionError.

    Raises:
        AttemptTimeout: it took longer than ``seconds``.
        RuntimeError: too many stuck threads for ``key``; nothing was run.
    """
    _check_stuck(key)
    attempt = _Attempt(factory, seconds)
    thread = threading.Thread(
        target=attempt.main, name=f"labctl-bounded-{key}", daemon=True
    )
    if on_start is not None:
        on_start(attempt.cancel)
    try:
        started = time.monotonic()
        thread.start()
        attempt.wait(thread)
    except BaseException:  # Ctrl-C: let the coroutine clean up, then go
        attempt.cancel()
        if thread.ident is not None:
            thread.join(GRACE_SECONDS)
        raise
    # Read after is_alive(): a thread that has ended has set its outcome.
    stuck = thread.is_alive()
    outcome = attempt.outcome
    if stuck:
        with _stuck_lock:
            _stuck.setdefault(key, []).append(thread)
        logger.warning(
            "A call to %s is stuck past its limit or cancellation, after "
            "%.1f s; leaving its thread behind until it ends",
            key,
            time.monotonic() - started,
        )
    if outcome is None:  # (less than ``seconds``: cancelled early)
        waited = time.monotonic() - started
        raise AttemptTimeout(min(seconds, waited), stuck=True)
    # (When only closing the loop is stuck, the outcome is known: use it.)
    result, error = outcome
    if isinstance(error, asyncio.CancelledError):
        # Not ours to pass on: in a caller's event loop it would look like
        # the caller's own task being cancelled.
        raise ConnectionError("the call was cancelled from inside") from error
    if stuck and isinstance(error, AttemptTimeout):
        # The coroutine ended, but closing the loop hangs (a name lookup on
        # an executor thread): another attempt would hang there too.
        raise AttemptTimeout(seconds, stuck=True) from error
    if error is not None:
        raise error
    return result
