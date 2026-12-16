"""The monitor daemon's power poller (#94 part 2): scheduling within a
strip's budget, the Kasa session (one query per reading), failures, and
the poller's storage and heartbeat."""

import asyncio
import time
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from labctl.core import timeutil
from labctl.core.config import PowerSamplingConfig
from labctl.power.base import MeteringNotSupportedError, PowerReading
from labctl.power.poller import (
    Device,
    DeviceWorker,
    Outlet,
    PowerPoller,
    Scheduler,
    _SessionLost,
    build_plan,
)

_real_sleep = asyncio.sleep


def reading(watts=5.0, at=None):
    return PowerReading(watts, 120.0, 0.04, at or timeutil.now(), True)


class TestScheduler:
    def test_baseline_round_robin(self):
        s = Scheduler(interval=5.0, watch_period=0.33)
        order = []
        now = 0.0
        for _ in range(3):
            i = s.pick(now, [1, 2, 3], set())
            order.append(i)
            s.done(i, now)
        assert sorted(order) == [1, 2, 3]
        assert s.pick(now + 1, [1, 2, 3], set()) is None
        assert s.next_due([1, 2, 3], set()) == 5.0
        assert s.pick(5.0, [1, 2, 3], set()) in (1, 2, 3)

    def test_watched_outlet_goes_first(self):
        s = Scheduler(interval=5.0, watch_period=0.33)
        for i in (1, 2, 3):
            s.done(i, 0.0)
        # All due at 5 s; outlet 2 is watched and due at 0.33 s.
        assert s.pick(0.4, [1, 2, 3], {2}) == 2
        s.done(2, 0.4)
        assert s.pick(5.0, [1, 2, 3], {2}) == 2

    def test_watches_cannot_starve_the_baseline(self):
        s = Scheduler(interval=5.0, watch_period=0.33)
        s.done(1, 0.0)
        s.done(2, 0.0)
        # Outlet 1 was due at 5 s; at 10 s it is a whole interval overdue.
        assert s.pick(9.9, [1, 2], {2}) == 2
        assert s.pick(10.0, [1, 2], {2}) == 1

    def test_a_suspect_outlet_goes_last_but_not_never(self):
        s = Scheduler(interval=5.0, watch_period=0.3)
        s.done(1, 0.0)
        s.done(2, 4.9)
        s.done(3, 0.0)
        # 1 is due and more overdue than the watched 2, but suspect.
        assert s.pick(6.0, [1, 2], {2}, suspect={1: 1}) == 2
        assert s.pick(5.1, [1, 2], set(), suspect={1: 1}) == 1  # alone due
        assert s.pick(34.0, [1, 3], set(), suspect={1: 1}) == 3
        # 30 s overdue: ahead of the watched outlet, as any starving one.
        assert s.pick(35.0, [1, 2], {2}, suspect={1: 1}) == 1
        # But not before the session has given a reading: several such
        # outlets would end every session before the watched one is read.
        assert s.pick(35.0, [1, 2], {2}, suspect={1: 1}, proven=False) == 2

    def test_paused_outlet_waits(self):
        s = Scheduler(interval=1.0, watch_period=0.1)
        s.pause(1, until=100.0)
        assert s.pick(50.0, [1], set()) is None
        assert s.pick(100.0, [1], set()) == 1

    def test_forget_drops_removed_outlets(self):
        s = Scheduler(interval=1.0, watch_period=0.1)
        s.done(1, 0.0)
        s.pause(2, 9.0)
        s.forget({3})
        assert s.last_read == {} and s.paused_until == {}


class TestBuildPlan:
    def test_groups_by_device_and_outlet(self, tmp_path):
        from labctl.core.manager import get_manager
        from labctl.core.models import PlugType

        m = get_manager(tmp_path / "labctl.db")
        for name, address, index in (
            ("a", "192.168.4.140", 3),
            ("b", " 192.168.4.140 ", 3),  # same outlet, address spelled apart
            ("c", "192.168.4.140", 4),
            ("d", "10.0.0.9", 1),
        ):
            m.assign_power_plug(m.create_sbc(name).id, PlugType.KASA, address, index)
        m.create_sbc("no-plug")

        plan = build_plan(m)

        strip = plan[("kasa", "192.168.4.140")]
        assert sorted(strip.outlets) == [3, 4]
        assert strip.outlets[3].sbc_names == ("a", "b")
        assert len(strip.outlets[3].sbc_ids) == 2
        assert plan[("kasa", "10.0.0.9")].outlets[1].sbc_names == ("d",)
        assert len(plan) == 2


def fake_poller(**cfg):
    config = PowerSamplingConfig(
        sample_interval_seconds=cfg.get("interval", 0.2),
        watch_hz=cfg.get("watch_hz", 50.0),
        strip_queries_per_second=cfg.get("qps", 200.0),
    )
    poller = SimpleNamespace(config=config, watched=set(), collected=[])
    poller.collect = lambda outlet, r: poller.collected.append((outlet.index, r))
    return poller


def device(*indexes, address="192.168.4.140"):
    return Device(
        key=("kasa", address),
        plug_type="kasa",
        address=address,
        outlets={
            i: Outlet(index=i, sbc_ids=(i * 10,), sbc_names=(f"b{i}",)) for i in indexes
        },
    )


def run_for(coro, seconds):
    """Run ``coro`` for ``seconds``, then cancel it; returns its exception
    if it ended on its own with one."""

    async def main():
        task = asyncio.create_task(coro)
        await _real_sleep(seconds)  # not a test's patched asyncio.sleep
        if task.done():
            return task.exception()
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        return None

    return asyncio.run(main())


class TestPoll:
    def worker(self, poller, *indexes):
        return DeviceWorker(poller, device(*indexes))

    def test_baseline_and_watched_rates(self):
        poller = fake_poller(interval=0.2, watch_hz=50.0, qps=200.0)
        worker = self.worker(poller, 1, 2)
        poller.watched = {20}  # outlet 2's board

        async def read(index):
            return reading()

        async def refresh():
            return None

        run_for(worker._poll(read, refresh, lambda: False, worker.slot), 0.6)

        counts = {i: sum(1 for x, _ in poller.collected if x == i) for i in (1, 2)}
        assert 2 <= counts[1] <= 5  # every 0.2 s
        assert counts[2] >= 10  # ~50 Hz, within the budget
        states = worker.board_states()
        assert states["b2"]["watched"] is True
        assert states["b2"]["rate_hz"] == 50.0
        assert states["b1"]["rate_hz"] == 5.0
        assert states["b1"]["state"] == "sampling"

    def test_the_period_is_timed_from_the_reads_start(self):
        """A slow device's response time isn't added to every period: at
        10 Hz with 40 ms reads, about 10 readings a second, not 7."""
        poller = fake_poller(interval=60.0, watch_hz=10.0, qps=1000.0)
        worker = self.worker(poller, 1)
        poller.watched = {10}

        async def read(index):
            await _real_sleep(0.04)
            return reading()

        run_for(worker._poll(read, AsyncMock(), lambda: False, worker.slot), 1.0)

        assert len(poller.collected) >= 8

    def test_watched_outlets_share_what_the_baseline_leaves(self):
        """#107 review: two watched outlets on one strip report what they
        can get, not each the full watch rate."""
        poller = fake_poller(interval=5.0, watch_hz=3.0, qps=4.0)
        worker = self.worker(poller, 1, 2, 3, 4, 5, 6)
        poller.watched = {20, 30}

        hot = worker.expected_rate(2, {2, 3})
        cold = worker.expected_rate(1, {2, 3})

        # 4/s - 0.1 (sysinfo) - 4 x 0.2 (baseline) = 3.1, shared by two.
        assert hot == pytest.approx(1.55)
        assert cold == 0.2
        # One watched: 4 - 0.1 - 5 x 0.2 = 2.9/s (the soak saw ~2.8 live).
        assert worker.expected_rate(2, {2}) == pytest.approx(2.9)
        assert self.worker(poller, 1, 2).expected_rate(2, {2}) == 3.0

    def test_budget_caps_the_rate(self):
        poller = fake_poller(interval=0.01, watch_hz=1000.0, qps=20.0)
        worker = self.worker(poller, 1, 2, 3)
        poller.watched = {10, 20, 30}

        async def read(index):
            return reading()

        run_for(worker._poll(read, AsyncMock(), lambda: False, worker.slot), 0.5)

        assert len(poller.collected) <= 12  # 20 a second, all outlets together

    def test_an_outlet_that_cannot_meter_is_paused(self):
        poller = fake_poller()
        worker = self.worker(poller, 1, 2)

        async def read(index):
            if index == 1:
                raise MeteringNotSupportedError("no meter on outlet 1")
            return reading()

        run_for(worker._poll(read, AsyncMock(), lambda: False, worker.slot), 0.5)

        assert {i for i, _ in poller.collected} == {2}
        states = worker.board_states()
        assert states["b1"] == {
            "state": "not_metering",
            "message": "no meter on outlet 1",
        }
        assert worker.scheduler.paused_until[1] > time.monotonic() + 500

    def test_a_refused_read_pauses_the_outlet_only(self):
        poller = fake_poller()
        worker = self.worker(poller, 1, 2)
        calls = []

        async def read(index):
            calls.append(index)
            if index == 1:
                raise RuntimeError("refused the meter read: busy")
            return reading()

        error = run_for(
            worker._poll(read, AsyncMock(), lambda: False, worker.slot), 0.5
        )

        assert error is None  # the session carries on
        assert calls.count(1) == 1
        assert worker.board_states()["b1"]["state"] == "error"
        assert "busy" in worker.board_states()["b1"]["message"]

    def test_a_transport_failure_ends_the_session(self):
        poller = fake_poller()
        worker = self.worker(poller, 1)

        async def read(index):
            raise OSError("connection reset")

        error = run_for(
            worker._poll(read, AsyncMock(), lambda: False, worker.slot), 0.5
        )

        assert isinstance(error, _SessionLost)
        assert isinstance(error.__cause__, OSError)

    def test_one_slow_outlet_does_not_stall_the_others(self):
        """#104: an outlet whose query times out loses the session each
        time. Never having been read, it was also the most overdue, so it
        went first after every reconnect and the others were never read."""
        poller = fake_poller(interval=0.05, qps=200.0)
        worker = self.worker(poller, 1, 2, 3)
        calls = []

        async def read(index):
            calls.append(index)
            if index == 1:
                await _real_sleep(0.05)  # QUERY_TIMEOUT, scaled
                raise TimeoutError()
            return reading()

        async def session():
            await worker._poll(read, AsyncMock(), lambda: False, worker.slot)

        worker._session = session
        with patch("labctl.power.poller.asyncio.sleep", new=_fast_sleep):
            run_for(worker.run(), 1.0)

        assert calls.count(1) == 2  # then it waits OUTLET_BACKOFF_SECONDS
        counts = [sum(1 for i, _ in poller.collected if i == n) for n in (2, 3)]
        assert min(counts) >= 5
        states = worker.board_states()
        assert states["b1"]["state"] == "error"
        assert "TimeoutError" in states["b1"]["message"]
        assert states["b2"]["state"] == "sampling"

    def test_a_devices_only_outlet_is_not_paused(self):
        """No others to protect: the reopening backoff paces it."""
        worker = self.worker(fake_poller(), 1)
        for _ in range(3):
            worker._strike(1, time.monotonic(), TimeoutError())
        assert worker.scheduler.paused_until == {}

    def test_an_outlet_that_keeps_failing_waits_longer(self):
        """With fixed waits, two bad outlets and the reopening backoff left
        the others almost unread."""
        worker = self.worker(fake_poller(), 1, 2)
        waits = []
        for _ in range(9):
            worker._strike(1, time.monotonic(), TimeoutError())
            until = worker.scheduler.paused_until.get(1)
            waits.append(until and round(until - time.monotonic()))
        assert waits == [None, 30, 60, 120, 240, 480, 600, 600, 600]

    def test_a_dead_device_does_not_pause_its_outlets(self):
        """So they are all read as soon as it recovers."""
        worker = self.worker(fake_poller(), 1, 2, 3)
        worker.outlet_state[3] = ("not_metering", "no meter")
        worker.scheduler.pause(3, time.monotonic() + 600)
        for _ in range(2):
            for index in (1, 2):
                worker._strike(index, time.monotonic(), TimeoutError())
        assert set(worker.scheduler.paused_until) == {3}
        assert worker.strikes == {}
        assert set(worker.outlet_state) == {3}

    def test_nor_when_a_board_is_on_an_outlet_it_does_not_have(self):
        """That outlet can't be read anyway: the others failing means that
        the device is at fault."""
        worker = self.worker(fake_poller(), 1, 7)

        async def read(index):
            if index == 7:
                raise RuntimeError("outlet 7 out of range")
            return reading()

        run_for(worker._poll(read, AsyncMock(), lambda: False, 0.001), 0.2)
        assert worker.refused == {7}
        for _ in range(2):  # the strip stops answering
            worker._strike(1, time.monotonic(), TimeoutError())
            worker._set_all("error", "lost")  # as run() does
        assert set(worker.scheduler.paused_until) == {7}

        worker.update(device(1))
        assert worker.refused == set()

    def test_a_new_watch_tries_a_waiting_outlet_at_once(self):
        """It may have recovered, and the watch may be over before its
        wait is."""
        poller = fake_poller(interval=0.05, watch_hz=50.0)
        worker = self.worker(poller, 1, 2)
        for _ in range(8):
            worker._strike(1, time.monotonic() - 60, TimeoutError())
        calls = []

        async def read(index):
            calls.append(index)
            return reading()

        def poll():
            run_for(worker._poll(read, AsyncMock(), lambda: False, 0.005), 0.2)

        poll()
        assert set(calls) == {2}
        poller.watched = {10}
        poll()
        assert calls.count(1) > 2
        assert worker.strikes == {}

    def test_a_new_watch_gives_a_failing_outlet_one_try(self):
        poller = fake_poller(interval=0.05, watch_hz=50.0)
        worker = self.worker(poller, 1, 2)
        for _ in range(8):
            worker._strike(1, time.monotonic() - 60, TimeoutError())
        poller.watched = {10}
        calls = []

        async def read(index):
            calls.append(index)
            if index == 1:
                raise TimeoutError()
            return reading()

        async def session():
            await worker._poll(read, AsyncMock(), lambda: False, 0.005)

        worker._session = session

        async def sleep(seconds):
            await _fast_sleep(seconds)

        with patch("labctl.power.poller.asyncio.sleep", new=sleep):
            run_for(worker.run(), 0.3)
        assert calls.count(1) == 1

    def test_a_healthy_watched_outlet_goes_before_failing_ones(self):
        """Three outlets stop answering at once: the watched one keeps
        being read between their retries."""
        poller = fake_poller(interval=0.05, watch_hz=50.0, qps=200.0)
        poller.watched = {40}
        worker = self.worker(poller, 1, 2, 3, 4)
        calls = []
        waits = []

        async def read(index):
            calls.append(index)
            if index != 4:
                await _real_sleep(0.03)  # QUERY_TIMEOUT, scaled
                raise TimeoutError()
            return reading()

        async def session():
            await worker._poll(read, AsyncMock(), lambda: False, worker.slot)

        async def sleep(seconds):
            if seconds >= 1:
                waits.append(seconds)
            await _fast_sleep(seconds)

        worker._session = session
        with patch("labctl.power.poller.asyncio.sleep", new=sleep):
            run_for(worker.run(), 1.0)

        assert len(poller.collected) >= 10
        assert [calls.count(i) for i in (1, 2, 3)] == [2, 2, 2]
        # From the first reading on, each loss starts from 1 s again.
        assert max(waits) <= 8
        first = calls.index(4)
        assert first <= 3  # each bad outlet once, at most, before it

    def test_a_good_session_resets_the_backoff(self):
        worker = self.worker(fake_poller(), 1)
        waits = []

        async def session():
            worker.gave_reading = len(waits) == 3
            raise _SessionLost() from OSError("reset")

        async def sleep(seconds):
            waits.append(seconds)
            await _real_sleep(0.001 if len(waits) < 6 else 10)

        worker._session = session
        with patch("labctl.power.poller.asyncio.sleep", new=sleep):
            run_for(worker.run(), 0.3)

        assert waits == [1, 2, 4, 1, 2, 4]

    def test_a_failed_refresh_ends_the_session(self):
        poller = fake_poller()
        worker = self.worker(poller, 1)

        async def refresh():
            raise TimeoutError()

        error = run_for(worker._poll(AsyncMock(), refresh, lambda: True, 0.01), 0.3)

        assert isinstance(error, _SessionLost)

    def test_run_reports_and_retries_a_lost_session(self, caplog):
        poller = fake_poller()
        worker = self.worker(poller, 1)
        attempts = []

        async def session():
            attempts.append(time.monotonic())
            raise _SessionLost() from OSError("no route to host")

        worker._session = session
        with patch("labctl.power.poller.asyncio.sleep", new=_fast_sleep):
            run_for(worker.run(), 0.3)

        assert len(attempts) >= 3
        assert worker.board_states()["b1"] == {
            "state": "error",
            "message": "OSError: no route to host",
        }
        assert "no route to host" in caplog.text

    def test_not_metering_survives_a_lost_session(self):
        """#107 review: a session error mustn't turn a known not_metering
        outlet back into 'sampling' (its pause stays, so it isn't read)."""
        poller = fake_poller()
        worker = self.worker(poller, 1, 2)
        worker.outlet_state[1] = ("not_metering", "no meter")
        worker.outlet_state[2] = ("error", "refused")

        worker._set_all("error", "OSError: reset")
        worker.state = "sampling"  # the session reopened

        states = worker.board_states()
        assert states["b1"] == {"state": "not_metering", "message": "no meter"}
        assert states["b2"]["state"] == "sampling"

    def test_a_missing_python_kasa_is_missing_extra(self):
        """#107 review: the Kasa session imports python-kasa itself; its
        absence is missing_extra, as on every other path."""
        poller = fake_poller()
        worker = self.worker(poller, 1)

        async def no_kasa():
            raise ModuleNotFoundError("No module named 'kasa'", name="kasa")

        worker._kasa_session = no_kasa
        run_for(worker.run(), 0.2)

        assert worker.board_states()["b1"]["state"] == "missing_extra"

    def test_a_broken_python_kasa_is_reported_as_broken(self):
        poller = fake_poller()
        worker = self.worker(poller, 1)

        async def broken():
            raise ImportError("cannot import name 'Module' from 'kasa'")

        worker._kasa_session = broken
        run_for(worker.run(), 0.2)

        state = worker.board_states()["b1"]
        assert state["state"] == "missing_extra"
        assert "cannot import name" in state["message"]

    def test_a_missing_kasa_extra_is_reported(self):
        from labctl.extras import MissingExtraError

        poller = fake_poller()
        worker = self.worker(poller, 1)

        async def session():
            raise MissingExtraError("kasa")

        worker._session = session
        run_for(worker.run(), 0.2)

        assert worker.board_states()["b1"]["state"] == "missing_extra"


async def _fast_sleep(seconds):
    await _real_sleep(min(seconds, 0.01))


class TestGenericSession:
    """Devices read with read_power() (a connection each): errors keep
    their meaning (#107 review)."""

    def run_with(self, error):
        from labctl.power.base import PowerMeter

        class Plug(PowerMeter):
            def read_power(self):
                raise error

        poller = fake_poller(interval=0.05)
        worker = DeviceWorker(
            poller,
            Device(
                key=("shelly", "10.0.0.5"),
                plug_type="shelly",
                address="10.0.0.5",
                outlets={1: Outlet(1, (10,), ("b1",))},
            ),
        )
        with patch("labctl.power.base.get_controller", return_value=Plug()):
            run_for(worker.run(), 0.3)
        return worker

    def test_not_metering_is_not_metering(self):
        worker = self.run_with(MeteringNotSupportedError("no energy module"))

        assert worker.board_states()["b1"] == {
            "state": "not_metering",
            "message": "no energy module",
        }
        assert worker.scheduler.paused_until[1] > time.monotonic() + 500

    def test_a_missing_library_is_missing_extra(self):
        from labctl.extras import MissingExtraError

        worker = self.run_with(MissingExtraError("kasa"))

        assert worker.board_states()["b1"]["state"] == "missing_extra"

    def test_the_reported_rate_is_capped_by_the_device(self):
        """#107 review: a watched outlet on a device read with read_power()
        is read at most once a second, and says so."""
        from labctl.power.base import PowerMeter

        class Plug(PowerMeter):
            def read_power(self):
                return reading()

        poller = fake_poller(interval=5.0, watch_hz=3.0, qps=4.0)
        poller.watched = {10}
        worker = DeviceWorker(
            poller,
            Device(
                key=("shelly", "10.0.0.5"),
                plug_type="shelly",
                address="10.0.0.5",
                outlets={1: Outlet(1, (10,), ("b1",))},
            ),
        )
        with patch("labctl.power.base.get_controller", return_value=Plug()):
            run_for(worker.run(), 0.3)

        assert worker.board_states()["b1"]["rate_hz"] == 1.0

    def test_reads_run_on_the_pollers_own_threads(self):
        """#107 review: slow read_power() calls get their own pool, so the
        heartbeat and store steps always have a thread."""
        import threading
        from concurrent.futures import ThreadPoolExecutor

        from labctl.power.base import PowerMeter

        names = []

        class Plug(PowerMeter):
            def read_power(self):
                names.append(threading.current_thread().name)
                return reading()

        poller = fake_poller(interval=0.05)
        poller.read_executor = ThreadPoolExecutor(1, thread_name_prefix="reads")
        worker = DeviceWorker(
            poller,
            Device(
                key=("shelly", "10.0.0.5"),
                plug_type="shelly",
                address="10.0.0.5",
                outlets={1: Outlet(1, (10,), ("b1",))},
            ),
        )
        try:
            with patch("labctl.power.base.get_controller", return_value=Plug()):
                run_for(worker.run(), 0.3)
        finally:
            poller.read_executor.shutdown()

        assert names and all(n.startswith("reads") for n in names)

    def test_a_device_with_no_meter_is_left_alone(self):
        """#107 review: when no outlet meters, the session closes until the
        recheck instead of re-reading the sysinfo every 10 s."""
        from labctl.power import poller as poller_module

        poller = fake_poller(interval=0.05)
        worker = DeviceWorker(poller, device(1, 2))
        refreshes = []

        async def read(index):
            raise MeteringNotSupportedError("no meter")

        async def refresh():
            refreshes.append(1)

        async def session():
            await worker._poll(read, refresh, lambda: not refreshes, 0.01)

        worker._session = session
        with patch.object(poller_module, "RECHECK_SECONDS", 30):
            run_for(worker.run(), 0.3)

        states = worker.board_states()
        assert {s["state"] for s in states.values()} == {"not_metering"}
        assert len(refreshes) == 1

    def test_reads_are_not_retried(self):
        """#104: the poller reads again itself; a retry would hold up the
        device's other outlets."""
        from labctl.power.kasa import KasaController

        seen = []

        def read_power(self):
            seen.append(self.read_retries)
            return reading()

        worker = DeviceWorker(fake_poller(), device(1))
        with patch.object(KasaController, "read_power", read_power):
            run_for(worker._generic_session(), 0.2)
        assert seen and set(seen) == {0}

    def test_a_failed_read_is_this_outlets_error(self):
        with (
            patch("labctl.power.poller.GENERIC_RETRY_SECONDS", 0.01),
            patch("labctl.power.poller.GENERIC_MAX_HZ", 100.0),
        ):
            worker = self.run_with(RuntimeError("read_power failed after 2 attempts"))

        assert worker.board_states()["b1"]["state"] == "error"
        assert "after 2 attempts" in worker.board_states()["b1"]["message"]

    @pytest.mark.parametrize("failures, state", [(1, "sampling"), (2, "error")])
    def test_one_failed_read_is_repeated_soon(self, failures, state):
        """A hiccup costs a watch 2 s of readings; only a second failure in
        a row costs OUTLET_BACKOFF_SECONDS."""
        from labctl.power.kasa import KasaController

        calls = []

        def read_power(self):
            calls.append(1)
            if 2 <= len(calls) < 2 + failures:
                raise RuntimeError("handshake refused")
            return reading()

        worker = DeviceWorker(fake_poller(interval=0.01), device(1))
        with (
            patch.object(KasaController, "read_power", read_power),
            patch("labctl.power.poller.GENERIC_RETRY_SECONDS", 0.01),
            patch("labctl.power.poller.GENERIC_MAX_HZ", 100.0),
        ):
            run_for(worker._generic_session(), 0.5)
        assert worker.board_states()["b1"]["state"] == state
        assert (len(calls) > 3) is (failures == 1)


class TestKasaSession:
    """On the recorded HS300: one sysinfo query, then one realtime query
    per reading, over the session opened once."""

    @pytest.fixture
    def strip(self):
        from kasa.iot import IotPlug

        from labctl.power import kasa as kasa_module
        from labctl.power.kasa import KasaController
        from tests.unit.test_power import TestKasaReadPower, _FakeKasaIotProtocol

        kasa_module._clear_kasa_caches()
        protocol = _FakeKasaIotProtocol(TestKasaReadPower._fixture())
        discovered = IotPlug("192.168.4.140", protocol=protocol)
        with (
            patch(
                "kasa.Discover.discover_single",
                new_callable=AsyncMock,
                return_value=discovered,
            ) as discover,
            patch.object(KasaController, "_load_credentials", return_value=None),
        ):
            yield protocol, discover
        kasa_module._clear_kasa_caches()

    def test_one_query_per_reading(self, strip):
        protocol, discover = strip
        poller = fake_poller(interval=0.05, qps=100.0)
        worker = DeviceWorker(poller, device(3, 4))

        run_for(worker.run(), 0.6)

        assert discover.await_count == 1
        kinds = ["sysinfo" if "system" in r else "realtime" for r in protocol.requests]
        assert kinds[0] == "sysinfo"
        assert kinds.count("sysinfo") == 1
        assert kinds.count("realtime") == len(poller.collected) >= 4
        outlet_3 = [r for i, r in poller.collected if i == 3]
        assert outlet_3[0].watts == 6.023
        assert outlet_3[0].outlet_on is True
        assert protocol.closed  # cancelled: the session is closed

    def test_switching_makes_the_state_unknown_and_rereads_it(self, strip):
        """#107 review: when an outlet stops drawing it may have just been
        switched off: that reading's outlet_on is unknown (the cached
        sysinfo says on), and the sysinfo is re-read."""
        protocol, _ = strip
        poller = fake_poller(interval=0.05, qps=100.0)
        worker = DeviceWorker(poller, device(3))
        outlet_3 = sorted(protocol.fixture["children"])[2]

        async def main():
            task = asyncio.create_task(worker.run())
            await _real_sleep(0.3)
            protocol.fixture["children"][outlet_3]["emeter"]["get_realtime"].update(
                power_mw=0, current_ma=0
            )
            await _real_sleep(0.3)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        asyncio.run(main())

        states = [r.outlet_on for _, r in poller.collected]
        watts = [r.watts for _, r in poller.collected]
        first_zero = watts.index(0.0)
        assert states[first_zero] is None  # the crossing reading
        assert all(s is True for s in states[:first_zero])
        sysinfo = [r for r in protocol.requests if "system" in r]
        assert len(sysinfo) == 2  # the start, and once after the crossing

    def test_an_outlet_out_of_range_is_an_outlet_error(self, strip):
        protocol, _ = strip
        poller = fake_poller(interval=0.05, qps=100.0)
        worker = DeviceWorker(poller, device(3, 9))

        run_for(worker.run(), 0.4)

        states = worker.board_states()
        assert states["b9"]["state"] == "error"
        assert "out of range" in states["b9"]["message"]
        assert states["b3"]["state"] == "sampling"


class TestPowerPoller:
    @pytest.fixture
    def manager(self, tmp_path):
        from labctl.core.manager import get_manager
        from labctl.core.models import PlugType

        m = get_manager(tmp_path / "labctl.db")
        for name, index in (("pi-a", 3), ("pi-b", 3), ("pi-c", 4)):
            m.assign_power_plug(
                m.create_sbc(name).id, PlugType.KASA, "192.168.4.140", index
            )
        return m

    @staticmethod
    def fake_session(watts=7.5):
        async def session(self):
            async def read(index):
                return reading(watts + index)

            await self._poll(read, AsyncMock(), lambda: False, self.slot)

        return session

    @staticmethod
    def wait_for(predicate, seconds=8.0):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if predicate():
                return True
            time.sleep(0.05)
        return False

    def test_samples_are_stored_with_a_heartbeat(self, manager):
        from labctl.power.samples import poller_status

        config = PowerSamplingConfig(
            sample_interval_seconds=0.1, strip_queries_per_second=50.0
        )
        poller = PowerPoller(manager, config)
        with patch.object(DeviceWorker, "_session", self.fake_session()):
            poller.start()
            try:
                assert self.wait_for(
                    lambda: manager.db.execute_one(
                        "SELECT COUNT(DISTINCT sbc_id) AS n FROM power_samples"
                    )["n"]
                    == 3
                )

                def sampling():
                    status = poller_status(manager.db)
                    boards = status.get("status", {}).get("boards", {})
                    return status["running"] and all(
                        boards.get(n, {}).get("state") == "sampling"
                        for n in ("pi-a", "pi-b", "pi-c")
                    )

                assert self.wait_for(sampling)
                status = poller_status(manager.db)
            finally:
                poller.stop()

        assert not poller.is_alive
        boards = status["status"]["boards"]
        assert set(boards) == {"pi-a", "pi-b", "pi-c"}
        assert boards["pi-a"]["state"] == "sampling"
        rows = manager.db.execute(
            "SELECT s.name, p.watts FROM power_samples p"
            " JOIN sbcs s ON s.id = p.sbc_id"
        )
        # pi-a and pi-b share outlet 3: the same reading, stored for both.
        assert {(r["name"], r["watts"]) for r in rows} == {
            ("pi-a", 10.5),
            ("pi-b", 10.5),
            ("pi-c", 11.5),
        }
        # Stopped: the heartbeat is cleared, so readers know at once.
        assert poller_status(manager.db)["heartbeat_at"] is None

    def test_a_watch_raises_the_rate(self, manager):
        from labctl.power.samples import add_watch

        config = PowerSamplingConfig(
            sample_interval_seconds=5.0, watch_hz=20.0, strip_queries_per_second=50.0
        )
        add_watch(manager.db, manager.get_sbc_by_name("pi-c").id, 5, "test")
        poller = PowerPoller(manager, config)
        with patch.object(DeviceWorker, "_session", self.fake_session()):
            poller.start()
            try:

                def count(name):
                    return manager.db.execute_one(
                        "SELECT COUNT(*) AS n FROM power_samples p"
                        " JOIN sbcs s ON s.id = p.sbc_id WHERE s.name = ?",
                        (name,),
                    )["n"]

                assert self.wait_for(lambda: count("pi-c") >= 20)
            finally:
                poller.stop()
        assert count("pi-a") <= 3  # the baseline: every 5 s

    def test_waits_while_another_poller_is_alive(self, manager):
        from labctl.power.samples import write_heartbeat

        write_heartbeat(manager.db, timeutil.now(), {})
        manager.db.execute(
            "UPDATE power_poller SET instance = 'other', hostname = 'elsewhere'"
        )
        poller = PowerPoller(manager, PowerSamplingConfig())
        with patch.object(DeviceWorker, "_session", self.fake_session()):
            poller.start()
            try:
                assert self.wait_for(lambda: poller.refused_by is not None, 3)
                assert "elsewhere" in poller.refused_by
            finally:
                started = time.monotonic()
                poller.stop()
        assert time.monotonic() - started < 2.0  # wakes when stopped
        assert (
            manager.db.execute_one("SELECT COUNT(*) AS n FROM power_samples")["n"] == 0
        )
        # The other poller's heartbeat is left alone.
        row = manager.db.execute_one("SELECT hostname FROM power_poller")
        assert row["hostname"] == "elsewhere"

    def test_stops_sampling_when_another_poller_takes_over(self, manager):
        """If this poller stalls and another takes the heartbeat row, it
        stops sampling (and storing) and waits (#107 review)."""
        from labctl.power import poller as poller_module
        from labctl.power.samples import write_heartbeat

        config = PowerSamplingConfig(
            sample_interval_seconds=0.1, strip_queries_per_second=50.0
        )
        poller = PowerPoller(manager, config)
        with (
            patch.object(DeviceWorker, "_session", self.fake_session()),
            patch.object(poller_module, "HEARTBEAT_SECONDS", 0.3),
        ):
            poller.start()
            try:
                assert self.wait_for(
                    lambda: manager.db.execute_one(
                        "SELECT COUNT(*) AS n FROM power_samples"
                    )["n"]
                    > 0
                )
                write_heartbeat(manager.db, timeutil.now(), {})
                manager.db.execute(
                    "UPDATE power_poller SET instance = 'other', hostname = 'elsewhere'"
                )
                assert self.wait_for(lambda: poller.refused_by is not None)
                n = manager.db.execute_one("SELECT COUNT(*) AS n FROM power_samples")[
                    "n"
                ]
                time.sleep(0.5)
                after = manager.db.execute_one(
                    "SELECT COUNT(*) AS n FROM power_samples"
                )["n"]
            finally:
                poller.stop()
        assert after == n  # no longer storing
        row = manager.db.execute_one("SELECT hostname FROM power_poller")
        assert row["hostname"] == "elsewhere"  # not cleared on stop

    def test_the_heartbeat_is_not_held_up_by_a_slow_store(self, manager):
        """#107 review: the heartbeat runs on its own task, so a store
        step waiting on a locked database can't make it go stale."""
        from labctl.power import poller as poller_module
        from labctl.power.samples import poller_status

        real_insert = poller_module.insert_samples

        def slow_insert(db, rows):
            time.sleep(1.5)
            return real_insert(db, rows)

        config = PowerSamplingConfig(
            sample_interval_seconds=0.1, strip_queries_per_second=50.0
        )
        poller = PowerPoller(manager, config)
        beats = []
        with (
            patch.object(DeviceWorker, "_session", self.fake_session()),
            patch.object(poller_module, "HEARTBEAT_SECONDS", 0.2),
            patch.object(poller_module, "insert_samples", slow_insert),
        ):
            poller.start()
            try:
                end = time.monotonic() + 2.5
                while time.monotonic() < end:
                    beats.append(poller_status(manager.db)["heartbeat_at"])
                    time.sleep(0.1)
            finally:
                poller.stop()
        assert len({b for b in beats if b}) >= 5  # beat while storing

    def test_a_database_error_is_not_reported_as_another_poller(self, manager, caplog):
        from labctl.power import poller as poller_module

        poller = PowerPoller(manager, PowerSamplingConfig())
        with patch.object(
            poller_module,
            "claim_heartbeat",
            side_effect=RuntimeError("database is locked"),
        ):
            poller.start()
            time.sleep(0.3)
            poller.stop()

        assert "can't claim the heartbeat (database)" in caplog.text
        assert "another is running" not in caplog.text
        assert poller.refused_by is None

    def test_dropping_readings_warns_once_until_stored_again(self, manager, caplog):
        from labctl.power import poller as poller_module

        poller = PowerPoller(manager, PowerSamplingConfig())
        outlet = Outlet(3, (manager.get_sbc_by_name("pi-a").id,), ("pi-a",))
        with patch.object(poller_module, "MAX_BUFFERED", 2):
            for _ in range(10):
                poller.collect(outlet, reading())
        assert caplog.text.count("isn't taking readings") == 1

        asyncio.run(poller._flush())

        assert "storing again; 8 readings were dropped" in caplog.text

    def test_the_last_heartbeat_finishes_before_the_row_is_cleared(self, manager):
        """#107 review: a claim already running in its thread when the
        poller stops is waited for, so it can't rewrite the row after it
        is cleared."""
        from labctl.power import poller as poller_module

        finished = []

        def slow_claim(*args, **kwargs):
            time.sleep(0.4)
            finished.append(time.monotonic())
            return True

        poller = PowerPoller(manager, PowerSamplingConfig())

        async def main():
            done = asyncio.Event()
            task = asyncio.create_task(poller._heartbeat_loop(done))
            await _real_sleep(0.05)  # the first claim is in its thread
            done.set()
            await task
            return time.monotonic()

        with patch.object(poller_module, "claim_heartbeat", slow_claim):
            ended = asyncio.run(main())

        assert finished and finished[0] <= ended

    def test_readings_after_a_possible_takeover_are_dropped(self, manager):
        """#107 review: the other poller may have sampled from
        POLLER_STALE_SECONDS after this one's last owned heartbeat."""
        from labctl.power.samples import POLLER_STALE_SECONDS

        poller = PowerPoller(manager, PowerSamplingConfig())
        outlet = Outlet(3, (manager.get_sbc_by_name("pi-a").id,), ("pi-a",))
        owned = timeutil.now() - timedelta(seconds=60)
        poller._owned_at = owned
        poller.collect(outlet, reading(at=owned + timedelta(seconds=10)))
        poller.collect(
            outlet, reading(at=owned + timedelta(seconds=POLLER_STALE_SECONDS + 5))
        )
        poller._drop_after_takeover()
        asyncio.run(poller._flush())

        assert (
            manager.db.execute_one("SELECT COUNT(*) AS n FROM power_samples")["n"] == 1
        )

    def test_readings_taken_before_a_takeover_are_stored(self, manager):
        poller = PowerPoller(manager, PowerSamplingConfig())
        sbc = manager.get_sbc_by_name("pi-a")
        poller.collect(Outlet(3, (sbc.id,), ("pi-a",)), reading())
        poller._lost = True

        asyncio.run(poller._flush())

        assert (
            manager.db.execute_one("SELECT COUNT(*) AS n FROM power_samples")["n"] == 1
        )

    def test_unstored_readings_are_kept_for_the_next_try(self, manager):
        poller = PowerPoller(manager, PowerSamplingConfig())
        outlet = Outlet(3, (1,), ("pi-a",))
        poller.collect(outlet, reading())

        with patch(
            "labctl.power.poller.insert_samples", side_effect=RuntimeError("locked")
        ):
            with pytest.raises(RuntimeError):
                asyncio.run(poller._flush())
        assert len(poller._buffer) == 1


class TestDaemon:
    def test_daemon_starts_and_stops_the_poller(self, monkeypatch):
        from labctl.health.alerts import AlertManager
        from labctl.health.daemon import MonitorDaemon

        poller = MagicMock()
        manager = MagicMock()
        manager.list_sbcs.return_value = []
        daemon = MonitorDaemon(
            manager, MagicMock(), MagicMock(spec=AlertManager), power_poller=poller
        )
        daemon.checker.check_all.return_value = {}
        monkeypatch.setattr("labctl.health.daemon.signal.signal", MagicMock())
        monkeypatch.setattr(
            "labctl.actuators.runtime.apply_safe_drive_on_startup",
            MagicMock(return_value={"held": [], "failed": []}),
        )
        monkeypatch.setattr("labctl.health.daemon.time.sleep", lambda _s: daemon.stop())

        daemon.start()

        poller.start.assert_called_once()
        poller.stop.assert_called_once()

    def test_the_poller_stops_when_the_daemon_fails(self, monkeypatch):
        """#107 review: an error after the poller started (a locked
        database) still stops it, so its heartbeat is cleared."""
        from labctl.health.alerts import AlertManager
        from labctl.health.daemon import MonitorDaemon

        poller = MagicMock()
        manager = MagicMock()
        manager.list_sbcs.side_effect = RuntimeError("database is locked")
        daemon = MonitorDaemon(
            manager, MagicMock(), MagicMock(spec=AlertManager), power_poller=poller
        )
        monkeypatch.setattr("labctl.health.daemon.signal.signal", MagicMock())
        monkeypatch.setattr(
            "labctl.actuators.runtime.apply_safe_drive_on_startup",
            MagicMock(return_value={"held": [], "failed": []}),
        )

        with pytest.raises(RuntimeError, match="locked"):
            daemon.start()

        poller.stop.assert_called_once()

    @pytest.mark.parametrize(
        "yaml, flag, expect",
        [
            ("", [], True),
            ("power_sampling:\n  enabled: false\n", [], False),
            ("", ["--no-power-sampling"], False),
        ],
    )
    def test_monitor_cli_builds_the_poller(self, tmp_path, yaml, flag, expect):
        from click.testing import CliRunner

        from labctl.cli import main

        cfg = tmp_path / "config.yaml"
        cfg.write_text(f"database_path: {tmp_path / 'lab.db'}\n{yaml}")
        with patch("labctl.health.MonitorDaemon") as daemon_cls:
            result = CliRunner().invoke(main, ["-c", str(cfg), "monitor", *flag])
        assert result.exit_code == 0, result.output
        poller = daemon_cls.call_args.kwargs["power_poller"]
        assert (poller is not None) is expect
