"""
Time limits on Kasa calls (#104, D024), with fake devices only.

The limits are scaled down: 0.5 s an attempt, and the rest to match.
"""

import asyncio
import importlib.util
import logging
import threading
import time
from unittest.mock import AsyncMock, patch

import kasa.iot  # noqa: F401 - slow, and otherwise inside the first attempt
import pytest

from labctl.power import PowerOutcomeUnknownError, PowerState, bounded
from labctl.power import kasa as kasa_module
from labctl.power.bounded import AttemptTimeout, run_bounded
from labctl.power.kasa import KasaController

HOST = "192.0.2.10"
ATTEMPT = 0.5
GRACE = 0.4
MARGIN = 1.0  # scheduling, on a busy machine; what is slow here takes 20 s


@pytest.fixture(autouse=True)
def small_limits(monkeypatch):
    for name, value in {
        "KASA_CALL_SECONDS": 6.0,
        "KASA_CONNECT_SECONDS": 0.0,
        "KASA_RETRY_DELAY_SECONDS": 0.05,
        "KASA_MIN_ATTEMPT_SECONDS": 0.1,
        "KASA_DISCONNECT_SECONDS": 0.15,
        "GRACE_SECONDS": GRACE,
        "_READ_BACK_SECONDS": 0.05 + 0.1 + GRACE,
    }.items():
        monkeypatch.setattr(kasa_module, name, value)
    monkeypatch.setattr(bounded, "GRACE_SECONDS", GRACE)
    monkeypatch.setattr(bounded, "_stuck", {})
    kasa_module._clear_kasa_caches()
    yield
    kasa_module._clear_kasa_caches()


@pytest.fixture(autouse=True)
def no_leaks():
    """No thread is left after a test (those about stuck threads release
    them first)."""
    before = set(threading.enumerate())
    yield
    end = time.monotonic() + 2
    while set(threading.enumerate()) - before and time.monotonic() < end:
        time.sleep(0.01)
    assert set(threading.enumerate()) - before == set()


class Strip:
    """A fake single-outlet device. ``updates`` and ``switches`` say how
    long each successive update/switch takes (the last repeats), or hold an
    exception to raise; ``applies``: whether a switch that doesn't answer
    takes effect all the same."""

    children: list = []
    alias = "fake"

    def __init__(self, on=False, updates=(0,), switches=(0,), applies=False):
        self.relay = on
        self.is_on = None  # as of the last update
        self.updates, self.switches = list(updates), list(switches)
        self.applies = applies
        self.update_calls = self.disconnects = self.discovered = 0
        self.sent = []
        self.disconnect_takes = 0

    @staticmethod
    async def _step(steps):
        step = steps.pop(0) if len(steps) > 1 else steps[0]
        if isinstance(step, BaseException):
            raise step
        await asyncio.sleep(step)

    async def update(self):
        self.update_calls += 1
        await self._step(self.updates)
        self.is_on = self.relay

    async def _switch(self, on):
        self.sent.append(on)
        if self.applies:
            self.relay = on
        await self._step(self.switches)
        self.relay = on

    async def turn_on(self):
        await self._switch(True)

    async def turn_off(self):
        await self._switch(False)

    async def disconnect(self):
        self.disconnects += 1
        await asyncio.sleep(self.disconnect_takes)


@pytest.fixture
def controller():
    """A function giving a controller whose device is a Strip."""
    patches = []

    def make(strip, timeout=ATTEMPT):
        async def discover(self):
            strip.discovered += 1
            return strip

        p = patch.object(KasaController, "_discover", discover)
        p.start()
        patches.append(p)
        return KasaController(HOST, timeout=timeout)

    yield make
    for p in reversed(patches):
        p.stop()


def direct(fn):
    return fn()


def in_loop(fn):
    """Call ``fn`` where an event loop is already running."""

    async def main():
        return fn()

    return asyncio.run(main())


both_paths = pytest.mark.parametrize("call", [direct, in_loop])


def timed(call, fn):
    """(result or exception, seconds); also: no thread left by then."""
    before = set(threading.enumerate())
    started = time.monotonic()
    try:
        result = call(fn)
    except Exception as e:  # noqa: BLE001 - returned
        result = e
    took = time.monotonic() - started
    if not bounded._stuck:
        assert set(threading.enumerate()) - before == set()
    return result, took


class TestReads:
    @both_paths
    def test_a_slow_read_times_out_per_attempt(self, controller, call):
        strip = Strip(updates=[20])
        error, took = timed(call, controller(strip).get_state)

        assert isinstance(error, RuntimeError)
        assert strip.update_calls == strip.disconnects == 3
        assert took < 3 * ATTEMPT + 2 * 0.05 + MARGIN
        for n in (1, 2, 3):
            assert f"attempt {n} of 3 timed out after 0.5 s" in str(error)
        assert "after 3 attempts: TimeoutError" in str(error)

    @both_paths
    def test_a_slow_read_succeeds_once_an_attempt_is_fast(self, controller, call):
        strip = Strip(on=True, updates=[20, 0])
        state, took = timed(call, controller(strip).get_state)

        assert state == PowerState.ON
        assert strip.update_calls == strip.disconnects == 2
        assert took < ATTEMPT + 0.05 + MARGIN

    def test_read_power_is_bounded(self, controller):
        strip = Strip(updates=[20])
        error, took = timed(direct, controller(strip).read_power)

        assert "attempt 2 of 2 timed out" in str(error)
        assert strip.disconnects == 2
        assert took < 2 * ATTEMPT + 0.05 + MARGIN

    def test_the_whole_call_is_bounded(self, controller, monkeypatch):
        """Attempts are cut short or skipped so the total holds."""
        monkeypatch.setattr(kasa_module, "KASA_CALL_SECONDS", 1.2)
        strip = Strip(updates=[20])
        error, took = timed(direct, controller(strip, timeout=5).get_state)

        assert took < 1.2
        assert strip.update_calls == strip.disconnects == 1
        assert "after 1 attempt: " in str(error)

    def test_a_timeout_is_remembered_for_the_strips_other_outlets(self, controller):
        """A page asking for every outlet in turn waits once."""
        strip = Strip(updates=[20])
        ctl = controller(strip)
        with pytest.raises(RuntimeError):
            ctl.get_state()
        error, took = timed(direct, KasaController(HOST, plug_index=2).get_state)

        assert took < 0.1
        assert "not asked again yet" in str(error)
        assert strip.update_calls == 3

    def test_the_timeout_outlives_a_call_but_is_forgotten(self, controller):
        """Longer than a call takes, so a page alternating between two dead
        strips doesn't ask either again; not for good."""
        strip = Strip(on=True, updates=[20, 20, 20, 0])
        ctl = controller(strip)
        with pytest.raises(RuntimeError):
            ctl.get_state()
        real = time.monotonic
        with patch.object(kasa_module.time, "monotonic", lambda: real() + 25):
            with pytest.raises(RuntimeError, match="not asked again yet"):
                ctl.get_state()
        with patch.object(kasa_module.time, "monotonic", lambda: real() + 35):
            assert ctl.get_state() == PowerState.ON

    def test_a_shortened_attempts_timeout_is_not_remembered(
        self, controller, monkeypatch
    ):
        """After a long wait for the lock an attempt may get less time than
        a slow strip needs; the next call has the full time."""
        strip = Strip(on=True, updates=[0.6])
        ctl = controller(strip, timeout=2)
        monkeypatch.setattr(kasa_module, "KASA_CALL_SECONDS", GRACE + 0.3)
        error, _ = timed(direct, ctl.get_state)
        assert "timed out after 0.3 s" in str(error)

        monkeypatch.setattr(kasa_module, "KASA_CALL_SECONDS", 6.0)
        assert ctl.get_state() == PowerState.ON

    def test_a_power_reading_forgets_the_timeout(self, controller):
        strip = Strip(on=True, updates=[20, 20, 20, 0])
        ctl = controller(strip)
        with pytest.raises(RuntimeError):
            ctl.get_state()
        with patch.object(ctl, "_reading_from_module", return_value="reading"):
            assert ctl.read_power() == "reading"
        assert ctl.get_state() == PowerState.ON

    def test_another_error_is_not_remembered(self, controller):
        strip = Strip(on=True, updates=[OSError("reset")] * 3 + [0])
        ctl = controller(strip)
        with pytest.raises(RuntimeError, match="reset"):
            ctl.get_state()
        assert ctl.get_state() == PowerState.ON

    def test_a_switch_forgets_the_timeout(self, controller):
        strip = Strip(updates=[20, 20, 20, 0])
        ctl = controller(strip)
        with pytest.raises(RuntimeError):
            ctl.get_state()
        assert ctl.power_on() is True
        assert ctl.get_state() == PowerState.ON


class TestHostLock:
    def test_waiting_for_the_lock_is_bounded(self, controller, monkeypatch):
        monkeypatch.setattr(kasa_module, "KASA_CALL_SECONDS", 1.2)
        strip = Strip()
        ctl = controller(strip)
        lock = kasa_module._get_host_lock(HOST)
        assert lock.acquire(0)
        for fn in (ctl.get_state, ctl.read_power, ctl.power_on):
            error, took = timed(direct, fn)
            assert took < 1.2 + MARGIN
            assert "other labctl calls to the device had not finished" in str(error)
            assert "nothing was sent" in str(error)
            assert not isinstance(error, PowerOutcomeUnknownError)
        lock.release()
        assert strip.discovered == 0

    @pytest.mark.parametrize("read", ["get_state", "read_power"])
    def test_a_switch_goes_before_a_slow_read(self, controller, read):
        """Else a page's read could use up the time of a cycle's "on", and
        leave the board off. The read starts again afterwards."""
        strip = Strip(updates=[20, 0])
        ctl = controller(strip, timeout=5)  # 5 s an attempt, 6 s a call
        results = []

        def reading():
            with patch.object(ctl, "_reading_from_module", return_value="reading"):
                results.append(getattr(ctl, read)())

        reader = threading.Thread(target=reading)
        reader.start()
        while strip.update_calls == 0:
            time.sleep(0.01)
        started = time.monotonic()
        assert KasaController(HOST, timeout=5).power_on() is True
        assert time.monotonic() - started < MARGIN
        reader.join(5)
        assert results == [PowerState.ON if read == "get_state" else "reading"]
        assert strip.sent == [True]
        assert strip.disconnects == strip.discovered == 3

    def test_a_read_goes_on_when_the_switch_gave_up(self):
        """Nor does a reader take the lock from a waiting switch."""
        lock = kasa_module._HostLock()
        cancelled = []
        assert lock.acquire(0)
        lock.set_cancel(lambda: cancelled.append(1))
        assert not lock.acquire(0.05, kasa_module._SWITCH)
        assert cancelled == [1] and not lock.switch_waiting

        got = []
        switch = threading.Thread(
            target=lambda: got.append(lock.acquire(5, kasa_module._SWITCH))
        )
        switch.start()
        while not lock.switch_waiting:
            time.sleep(0.005)
        assert not lock.acquire(0.05)  # a read
        lock.release()
        switch.join(5)
        assert got == [True]
        assert not lock.acquire(0)

    def test_a_waiting_state_read_uses_a_late_answer(self, controller, monkeypatch):
        """The call ahead may answer when no attempt would fit any more:
        the monitor reads all of a strip's outlets at once."""
        monkeypatch.setattr(kasa_module, "KASA_CALL_SECONDS", 2.0)
        monkeypatch.setattr(kasa_module, "KASA_MIN_ATTEMPT_SECONDS", 1.5)
        strip = Strip()
        ctl = controller(strip)
        lock = kasa_module._get_host_lock(HOST)
        assert lock.acquire(0)

        def answer():
            kasa_module._store_host_state(HOST, {1: True})
            lock.release()

        timer = threading.Timer(1.0, answer)  # after 2.0 - 1.5 - GRACE
        timer.start()
        assert ctl.get_state() == PowerState.ON
        timer.join()
        assert strip.discovered == 0

    def test_the_lock_is_free_after_a_timeout(self, controller):
        ctl = controller(Strip(updates=[20]))
        with pytest.raises(RuntimeError):
            ctl.get_state()
        lock = kasa_module._get_host_lock(HOST)
        assert lock.acquire(0)
        lock.release()


class TestSwitching:
    @both_paths
    def test_a_slow_switch_is_not_repeated(self, controller, call):
        """The outlet is read instead, and the outcome is unknown."""
        strip = Strip(on=False, switches=[20])
        error, took = timed(call, controller(strip).power_on)

        assert isinstance(error, PowerOutcomeUnknownError)
        assert error.state == PowerState.OFF
        assert strip.sent == [True]  # once
        assert strip.disconnects == strip.discovered == 2  # the switch, the read
        assert took < 2 * ATTEMPT + 0.05 + MARGIN
        message = str(error)
        assert "attempt 1 of 3 timed out after 0.5 s" in message
        assert "outcome is unknown" in message
        assert "now reads off" in message

    def test_a_slow_switch_that_worked_is_a_success(self, controller, caplog):
        strip = Strip(on=True, switches=[20], applies=True)
        with caplog.at_level(logging.WARNING, logger="labctl.power.kasa"):
            assert controller(strip).power_off() is True
        assert strip.sent == [False]
        assert "reads off, so the command worked" in caplog.text
        assert not [r for r in caplog.records if r.levelno >= logging.ERROR]

    def test_an_unreadable_outlet_is_unknown(self, controller):
        strip = Strip(updates=[0, 20], switches=[20])
        with pytest.raises(PowerOutcomeUnknownError) as exc:
            controller(strip).power_on()
        assert exc.value.state == PowerState.UNKNOWN
        assert "could not be read afterwards" in str(exc.value)
        assert strip.sent == [True]
        assert strip.disconnects == strip.discovered

    def test_a_slow_connect_is_retried(self, controller):
        """Nothing had been sent."""
        strip = Strip(updates=[20, 0])
        assert controller(strip).power_on() is True
        assert strip.sent == [True]

    def test_never_sent_is_said(self, controller):
        strip = Strip(updates=[20])
        with pytest.raises(RuntimeError) as exc:
            controller(strip).power_on()
        assert not isinstance(exc.value, PowerOutcomeUnknownError)
        assert "the switch command was not sent" in str(exc.value)
        assert strip.sent == []

    @pytest.mark.parametrize("error", [OSError("reset"), RuntimeError("closed")])
    def test_a_lost_answer_is_checked_before_sending_again(self, controller, error):
        worked = Strip(switches=[error, 0], applies=True)
        assert controller(worked).power_on() is True
        assert worked.sent == [True]  # the second attempt found it on

        lost = Strip(switches=[error, 0])
        assert controller(lost).power_on() is True
        assert lost.sent == [True, True]  # found off first

    def test_a_switch_that_keeps_failing_reports_the_state(self, controller):
        strip = Strip(switches=[OSError("refused")])
        with pytest.raises(PowerOutcomeUnknownError, match="now reads off"):
            controller(strip).power_on()


class _Transport:
    """Under python-kasa's real IOT protocol and device classes: counts the
    switch commands that go out, each ending in ``failure``."""

    def __init__(self, fixture, failure):
        from tests.unit.test_power import _FakeKasaIotProtocol

        self.fake = _FakeKasaIotProtocol(fixture, HOST)
        self.failure = failure
        self.switches = 0
        self._host, self._port, self._config = HOST, None, self.fake.config

    async def send(self, request):
        if "set_relay_state" in request:
            self.switches += 1
            raise self.failure
        return await self.fake.query(request)

    async def close(self):
        pass

    async def reset(self):
        pass


@pytest.mark.parametrize(
    "failure, sent", [("TimeoutError", 1), ("_ConnectionError", 3)]
)
def test_python_kasa_does_not_repeat_the_switch(monkeypatch, failure, sent):
    """Its protocol sends a lost request again up to 3 times by default,
    without reading the outlet. A timeout, which an IOT device wraps in a
    plain KasaException, ends the switching; after a lost connection each
    of labctl's attempts reads the outlet and sends once."""
    from kasa import exceptions
    from kasa.iot import IotStrip

    from tests.unit.test_power import TestKasaStripDiscoveredAsPlug

    try:
        from kasa.protocols import IotProtocol
    except ImportError:  # python-kasa 0.7
        from kasa.iotprotocol import IotProtocol

    monkeypatch.setattr(kasa_module, "KASA_CALL_SECONDS", 20.0)
    transport = _Transport(
        TestKasaStripDiscoveredAsPlug._fixture(), getattr(exceptions, failure)("lost")
    )

    async def discover(self):
        return IotStrip(HOST, protocol=IotProtocol(transport=transport))

    with patch.object(KasaController, "_discover", discover):
        with pytest.raises(PowerOutcomeUnknownError, match="now reads off"):
            KasaController(HOST, plug_index=1, timeout=3).power_on()
    assert transport.switches == sent


class TestCycle:
    def test_off_unknown_stops_the_cycle(self, controller):
        strip = Strip(on=True, switches=[20])
        with pytest.raises(PowerOutcomeUnknownError) as exc:
            controller(strip).power_cycle(delay=0)
        assert strip.sent == [False]  # neither repeated nor switched on
        assert "may or may not have happened" in str(exc.value)
        assert "now reads on" in str(exc.value)

    def test_on_unknown_says_it_was_switched_off(self, controller):
        strip = Strip(on=True, switches=[0, 20])
        with pytest.raises(PowerOutcomeUnknownError) as exc:
            controller(strip).power_cycle(delay=0)
        assert strip.sent == [False, True]
        assert "was switched off, but not confirmed on" in str(exc.value)
        assert exc.value.state == PowerState.OFF

    def test_a_plain_failure_to_switch_on_says_so_too(self, controller):
        strip = Strip(on=True, updates=[0, 20])
        with pytest.raises(RuntimeError, match="was switched off") as exc:
            controller(strip).power_cycle(delay=0)
        assert not isinstance(exc.value, PowerOutcomeUnknownError)

    def test_on_waits_for_another_switch_of_the_strip(self, controller, monkeypatch):
        """However long that one takes, and ahead of others: giving up
        would leave the board off."""
        monkeypatch.setattr(kasa_module, "KASA_CALL_SECONDS", 3.0)
        monkeypatch.setattr(kasa_module, "KASA_MIN_ATTEMPT_SECONDS", 1.0)
        strip = Strip(on=True)
        ctl = controller(strip, timeout=2)
        lock = kasa_module._get_host_lock(HOST)
        order = []

        def off():
            assert lock.acquire(0)  # another outlet's switch, from now on
            threading.Timer(1.5, lock.release).start()
            return True

        def other():
            if lock.acquire(5, kasa_module._SWITCH):
                order.append(list(strip.sent))
                lock.release()

        waiting = threading.Timer(0.2, other)
        waiting.start()
        with patch.object(ctl, "power_off", off):
            assert ctl.power_cycle(delay=0) is True
        waiting.join()
        assert order == [[True]]  # the "on" went first

        assert lock.acquire(0)  # a plain switch gives up sooner
        error, took = timed(direct, ctl.power_on)
        lock.release()
        assert "nothing was sent" in str(error)
        assert took < 1.05 + MARGIN


class TestCleanup:
    def test_cancelled_while_connecting(self):
        """There is no device yet; python-kasa closes its own socket."""
        closed = []

        async def discover(**kwargs):
            try:
                await asyncio.sleep(20)
            finally:
                closed.append(1)

        ctl = KasaController(HOST, timeout=ATTEMPT)
        with (
            patch("kasa.Discover.discover_single", discover),
            patch.object(ctl, "_load_credentials", return_value=None),
        ):
            error, took = timed(direct, ctl.get_state)
        assert isinstance(error, RuntimeError)
        assert len(closed) == 3
        assert took < 3 * ATTEMPT + 0.1 + MARGIN

    def test_a_hanging_disconnect_is_bounded(self, controller):
        strip = Strip(on=True)
        strip.disconnect_takes = 20
        state, took = timed(direct, controller(strip, timeout=2).get_state)
        assert state == PowerState.ON  # the result isn't lost
        assert took < 0.15 + MARGIN

    @both_paths
    @pytest.mark.parametrize("action", ["get_state", "power_on"])
    def test_an_answer_stands_when_time_runs_out_disconnecting(
        self, controller, monkeypatch, action, call
    ):
        monkeypatch.setattr(kasa_module, "KASA_DISCONNECT_SECONDS", 5.0)
        strip = Strip(on=True)
        strip.disconnect_takes = 20
        result, took = timed(call, getattr(controller(strip), action))
        assert result == (PowerState.ON if action == "get_state" else True)
        assert strip.discovered == 1  # neither retried nor read back
        assert took < ATTEMPT + MARGIN

    def test_importing_python_kasa_is_not_timed(self, controller, monkeypatch):
        """It may take seconds in a fresh process on a loaded host."""
        slow = []

        def preload():
            time.sleep(ATTEMPT + GRACE + 0.1)
            slow.append(1)

        monkeypatch.setattr(kasa_module, "_preload_kasa", preload)
        monkeypatch.setattr(kasa_module, "KASA_CALL_SECONDS", ATTEMPT + GRACE)
        strip = Strip(on=True)
        assert controller(strip).get_state() == PowerState.ON
        assert slow == [1]

    def test_a_failing_disconnect_does_not_hide_the_timeout(self, controller):
        strip = Strip(updates=[20])
        strip.disconnect = AsyncMock(side_effect=OSError("already closed"))
        with pytest.raises(RuntimeError, match="timed out after 0.5 s"):
            controller(strip).get_state()
        assert strip.disconnect.await_count == 3


class TestRunBounded:
    @both_paths
    def test_result_and_error(self, call):
        async def ok():
            return 5

        async def bad():
            raise ValueError("x")

        assert call(lambda: run_bounded(ok, 1, key="k")) == 5
        with pytest.raises(ValueError):
            call(lambda: run_bounded(bad, 1, key="k"))

    @both_paths
    def test_a_cancellation_from_inside_is_an_ordinary_error(self, call):
        async def cancelled():
            raise asyncio.CancelledError

        with pytest.raises(ConnectionError, match="cancelled from inside"):
            call(lambda: run_bounded(cancelled, 1, key="k"))

    def test_the_devices_own_timeout_is_kept(self):
        async def own():
            raise TimeoutError("no answer to discovery")

        with pytest.raises(TimeoutError, match="no answer") as exc:
            run_bounded(own, 1, key="k")
        assert not isinstance(exc.value, AttemptTimeout)

    @both_paths
    def test_a_stuck_thread_does_not_hold_the_caller(self, controller, call):
        """Blocking code can't be cancelled: the caller returns anyway, the
        read isn't repeated, and the thread ends when the block does."""
        release = threading.Event()

        async def stuck():
            release.wait(10)

        strip = Strip()
        strip.update = stuck
        try:
            error, took = timed(call, controller(strip).get_state)
            assert took < ATTEMPT + GRACE + MARGIN
            assert "attempt 1 of 3 timed out after 0.5 s and is stuck" in str(error)
            (thread,) = bounded._stuck[HOST]
            assert thread.daemon
        finally:
            release.set()
        thread.join(2)
        assert not thread.is_alive()

    def test_a_hung_name_lookup_is_not_repeated(self, controller):
        """It hangs on an executor thread: the attempt itself can be
        cancelled, but closing its loop can't."""
        release = threading.Event()

        async def lookup():
            await asyncio.get_running_loop().run_in_executor(None, release.wait, 10)

        strip = Strip()
        strip.update = lookup
        try:
            error, took = timed(direct, controller(strip).get_state)
            assert took < ATTEMPT + GRACE + MARGIN
            assert "attempt 1 of 3 timed out after 0.5 s and is stuck" in str(error)
            (thread,) = bounded._stuck[HOST]
        finally:
            release.set()
        thread.join(2)
        assert strip.discovered == 1

    def test_a_stuck_attempt_cannot_switch_later(self, controller):
        """The caller was told nothing was sent; that stays true."""
        release = threading.Event()

        async def stuck():
            release.wait(10)

        strip = Strip()
        strip.update = stuck
        try:
            with pytest.raises(RuntimeError, match="was not sent"):
                controller(strip).power_on()
        finally:
            release.set()
        for thread in bounded._stuck[HOST]:
            thread.join(2)
        assert strip.sent == []

    def test_stuck_threads_are_limited(self):
        release = threading.Event()

        async def stuck():
            release.wait(10)

        async def ok():
            return 1

        try:
            for _ in range(bounded.MAX_STUCK):
                with pytest.raises(AttemptTimeout):
                    run_bounded(stuck, 0.05, key="a")
            with pytest.raises(RuntimeError, match="still stuck"):
                run_bounded(ok, 1, key="a")
            assert run_bounded(ok, 1, key="b") == 1  # another device
        finally:
            release.set()
        for thread in bounded._stuck["a"]:
            thread.join(2)
        assert run_bounded(ok, 1, key="a") == 1

    def test_a_stuck_executor_thread_keeps_the_result(self):
        """A name lookup still running when the attempt is over holds up
        the loop's closing, not the caller, and its outcome is used."""
        release = threading.Event()

        async def lookup():
            asyncio.get_running_loop().run_in_executor(None, release.wait, 10)
            return "done"

        started = time.monotonic()
        try:
            assert run_bounded(lookup, 0.2, key="k") == "done"
            assert time.monotonic() - started < 0.2 + GRACE + MARGIN
        finally:
            release.set()

    def test_ctrl_c_cancels_and_cleans_up(self):
        running = threading.Event()
        cleaned = threading.Event()

        async def slow():
            running.set()
            try:
                await asyncio.sleep(20)
            finally:
                cleaned.set()

        def wait(attempt, thread):
            running.wait(2)
            raise KeyboardInterrupt

        started = time.monotonic()
        with (
            patch.object(bounded._Attempt, "wait", wait),
            pytest.raises(KeyboardInterrupt),
        ):
            run_bounded(slow, 10, key="k")
        assert cleaned.is_set()
        assert time.monotonic() - started < 1

    def test_cancelling_a_stuck_attempt_frees_the_caller(self):
        """A switch is waiting: not the time limit but the grace counts."""
        release = threading.Event()

        async def stuck():
            release.wait(10)

        def cancel_soon(cancel):
            threading.Timer(0.1, cancel).start()

        started = time.monotonic()
        try:
            with pytest.raises(AttemptTimeout) as exc:
                run_bounded(stuck, 8, key="k", on_start=cancel_soon)
            assert time.monotonic() - started < 0.1 + GRACE + MARGIN
            assert exc.value.stuck and exc.value.seconds < 8
        finally:
            release.set()

    def test_cancelled_before_it_starts(self):
        ran = []

        async def call():
            ran.append(1)

        with pytest.raises(ConnectionError):
            run_bounded(call, 8, key="k", on_start=lambda cancel: cancel())
        assert ran == []


def test_the_documented_limits():
    """The real numbers (the fixture's are scaled): a cycle at the default
    delay, and REST's read after it, fit in 60 s."""
    spec = importlib.util.find_spec("labctl.power.kasa")
    fresh = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fresh)
    assert fresh.KASA_CALL_SECONDS == 18
    assert 3 * fresh.KASA_CALL_SECONDS + 3 < 60
