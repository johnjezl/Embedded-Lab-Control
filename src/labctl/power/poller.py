"""
The monitor daemon's power poller (#94 part 2, D017).

One thread, running an asyncio loop, with one task per plug device (a
strip, or a single plug). Each task keeps one session to its device open
and reads its metered outlets in turn, within the device's query budget
(``power_sampling.strip_queries_per_second``, all its outlets together):

- every outlet about every ``sample_interval_seconds`` (the baseline);
- a watched outlet (MCP ``power_watch``) at ``watch_hz``, ahead of the
  baseline, except that a baseline outlet overdue by a whole interval goes
  first, so watches can't starve it.

On a Kasa IOT device (HS300, KP115) a reading is one query (the outlet's
``emeter.get_realtime``) over the open KLAP session; the sysinfo (the
outlets' ids and relay states) is queried every ``SYSINFO_SECONDS``. Other
metering devices are read with ``read_power()``, a connection each time,
no faster than once a second.

Readings are stored in ``power_samples`` (one row per board on the outlet),
a heartbeat in ``power_poller`` every few seconds, and samples past
``retention_days`` are deleted hourly. The poller refuses to start while
another process's poller is alive: two would store every reading twice.
The poller doesn't take the per-strip lock that orders switching: an open
session adds no handshakes, which are what the strip rate-limits.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import timedelta
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Collection, Optional

from labctl.core import timeutil
from labctl.core.manager import outlet_key
from labctl.extras import BrokenExtraError, MissingExtraError, is_missing
from labctl.power.base import MeteringNotSupportedError, PowerMeter, PowerReading
from labctl.power.samples import (
    HEARTBEAT_SECONDS,
    POLLER_STALE_SECONDS,
    claim_heartbeat,
    clear_heartbeat,
    insert_samples,
    other_poller_running,
    prune_samples,
    watched_sbc_ids,
)

if TYPE_CHECKING:
    from labctl.core.config import PowerSamplingConfig
    from labctl.core.manager import ResourceManager

logger = logging.getLogger(__name__)

#: A device's sysinfo (outlet ids, relay states) is queried this often.
SYSINFO_SECONDS = 10.0
#: The boards and their plugs are re-read from the database this often.
PLAN_SECONDS = 10.0
#: Readings are written, and watches re-read, this often.
FLUSH_SECONDS = 1.0
#: Samples older than the retention are deleted this often.
PRUNE_SECONDS = 3600.0
#: One query (or connection) may take this long before it counts as failed.
QUERY_TIMEOUT = 10.0
#: An outlet that can't be metered is tried again after this long.
RECHECK_SECONDS = 600.0
#: An outlet whose read failed (the device answered, wrongly) waits this
#: long before it is read again.
OUTLET_BACKOFF_SECONDS = 30.0
#: An outlet whose reads lose the session this many times in a row (a query
#: that times out, say) waits that long too, and twice as long each further
#: time (up to RECHECK_SECONDS), so it can't keep the device's other outlets
#: from being read (#104).
OUTLET_STRIKES = 2
#: A lost session is reopened after 1 s, then 2, 4 ... up to this.
MAX_BACKOFF_SECONDS = 60.0
#: Readings kept in memory while the database refuses them.
MAX_BUFFERED = 20_000
#: The fastest a device read with read_power() (a connection each) is read.
GENERIC_MAX_HZ = 1.0
#: Its outlet's first failed read is repeated after this long; after another
#: in a row it waits OUTLET_BACKOFF_SECONDS.
GENERIC_RETRY_SECONDS = 2.0
#: Threads for reads by read_power() (other devices than Kasa IOT).
READ_THREADS = 4
#: An outlet drawing at least this much is taken to be drawing; crossing
#: it makes the poller re-read the relay states.
DRAWING_WATTS = 0.5


@dataclass(frozen=True)
class Outlet:
    """A metered outlet and the boards on it (more than one: shared)."""

    index: int
    sbc_ids: tuple[int, ...]
    sbc_names: tuple[str, ...]


@dataclass
class Device:
    """A plug device and its outlets with boards on them."""

    key: tuple[str, str]  # (plug type, address as compared)
    plug_type: str
    address: str
    outlets: dict[int, Outlet] = field(default_factory=dict)


def build_plan(manager: "ResourceManager") -> dict[tuple[str, str], Device]:
    """The devices to poll: every board's plug, grouped by device (type
    and address, compared as the sharing rule does) and outlet."""
    boards: dict[tuple[str, str], dict[int, list[tuple[int, str]]]] = {}
    addresses: dict[tuple[str, str], str] = {}
    for sbc in manager.list_sbcs():
        plug = sbc.power_plug
        if plug is None:
            continue
        plug_type, address, index = outlet_key(
            plug.plug_type, plug.address, plug.plug_index
        )
        key = (plug_type, address)
        addresses.setdefault(key, plug.address.strip())
        boards.setdefault(key, {}).setdefault(index, []).append((sbc.id, sbc.name))
    plan = {}
    for key, outlets in boards.items():
        device = Device(key=key, plug_type=key[0], address=addresses[key])
        for index, on in outlets.items():
            on = sorted(on, key=lambda b: b[1])
            device.outlets[index] = Outlet(
                index=index,
                sbc_ids=tuple(b[0] for b in on),
                sbc_names=tuple(b[1] for b in on),
            )
        plan[key] = device
    return plan


class Scheduler:
    """Which outlet of one device to read next (see the module doc).

    Pure: it is given the monotonic time, and told what was read when.
    """

    def __init__(self, interval: float, watch_period: float):
        self.interval = interval
        self.watch_period = watch_period
        self.last_read: dict[int, float] = {}
        self.paused_until: dict[int, float] = {}

    def period(self, index: int, watched: set[int]) -> float:
        return self.watch_period if index in watched else self.interval

    def due(self, index: int, watched: set[int]) -> float:
        last = self.last_read.get(index)
        due = float("-inf") if last is None else last + self.period(index, watched)
        return max(due, self.paused_until.get(index, float("-inf")))

    def pick(
        self,
        now: float,
        outlets: list[int],
        watched: set[int],
        suspect: Collection[int] = (),
        proven: bool = True,
    ) -> Optional[int]:
        """The outlet to read now, or None if none is due. A ``suspect``
        one (its last read lost the session) goes after every other, until
        it is overdue by OUTLET_BACKOFF_SECONDS and the session is
        ``proven`` (has given a reading)."""
        due = {i: self.due(i, watched) for i in outlets}
        ready = [i for i in outlets if due[i] <= now]
        if not ready:
            return None
        ready = [
            i
            for i in ready
            if i not in suspect or (proven and now - due[i] >= OUTLET_BACKOFF_SECONDS)
        ] or ready
        starving = [
            i for i in ready if i not in watched and now - due[i] >= self.interval
        ]
        if starving:
            return min(starving, key=lambda i: due[i])
        hot = [i for i in ready if i in watched]
        return min(hot or ready, key=lambda i: due[i])

    def next_due(self, outlets: list[int], watched: set[int]) -> Optional[float]:
        return min((self.due(i, watched) for i in outlets), default=None)

    def done(self, index: int, now: float) -> None:
        self.last_read[index] = now
        self.paused_until.pop(index, None)

    def pause(self, index: int, until: float) -> None:
        """Skip an outlet until ``until`` (it can't be metered, or failed)."""
        self.paused_until[index] = until

    def forget(self, keep: set[int]) -> None:
        for d in (self.last_read, self.paused_until):
            for index in [i for i in d if i not in keep]:
                del d[index]


class _SessionLost(Exception):
    """The device session failed: reopen it."""


class DeviceWorker:
    """Polls one device's outlets (an asyncio task)."""

    def __init__(self, poller: "PowerPoller", device: Device):
        self.poller = poller
        self.device = device
        self.state = "connecting"
        self.message: Optional[str] = None
        cfg = poller.config
        self.scheduler = Scheduler(
            interval=cfg.sample_interval_seconds, watch_period=1.0 / cfg.watch_hz
        )
        self.slot = 1.0 / cfg.strip_queries_per_second
        self.active_slot = self.slot  # the slot the running session uses
        self.outlet_state: dict[int, tuple[str, Optional[str]]] = {}
        self.last_sample_at: dict[int, str] = {}
        self.strikes: dict[int, int] = {}  # reads in a row that lost the session
        # Outlets the device last answered for without a reading (one it
        # doesn't have, say). Kept through a lost session.
        self.refused: set[int] = set()
        self.was_watched: set[int] = set()
        self.gave_reading = False  # this session, so far

    # -- the plan and the poller's view ------------------------------------

    def update(self, device: Device) -> None:
        self.device = device
        self.scheduler.forget(set(device.outlets))
        self.refused &= set(device.outlets)
        for per_outlet in (self.outlet_state, self.strikes):
            for index in [i for i in per_outlet if i not in device.outlets]:
                del per_outlet[index]

    def watched(self) -> set[int]:
        ids = self.poller.watched
        return {o.index for o in self.device.outlets.values() if ids & set(o.sbc_ids)}

    def expected_rate(self, index: int, watched: set[int]) -> float:
        """The readings a second this outlet can expect: its period, within
        the device's query slot shared by the outlets read (the sysinfo
        re-read takes slots too). Watched outlets share what the baseline
        leaves."""
        budget = 1.0 / self.active_slot
        if self.device.plug_type == "kasa":
            budget -= 1.0 / SYSINFO_SECONDS
        readable = [
            i
            for i in self.device.outlets
            if self.outlet_state.get(i, ("sampling",))[0] == "sampling"
        ]
        hot = [i for i in readable if i in watched]
        cold = [i for i in readable if i not in watched]
        baseline = 1.0 / self.scheduler.interval
        if index not in watched:
            return max(0.0, min(baseline, budget / max(1, len(readable))))
        spare = max(0.0, budget - baseline * len(cold))
        return min(1.0 / self.scheduler.watch_period, spare / max(1, len(hot)))

    def board_states(self) -> dict[str, dict[str, Any]]:
        out = {}
        watched = self.watched()
        for o in self.device.outlets.values():
            state, message = self.outlet_state.get(o.index, (self.state, self.message))
            entry: dict[str, Any] = {"state": state}
            if message:
                entry["message"] = message
            if state == "sampling":
                entry["rate_hz"] = round(self.expected_rate(o.index, watched), 3)
                entry["watched"] = o.index in watched
            if o.index in self.last_sample_at:
                entry["last_sample_at"] = self.last_sample_at[o.index]
            for name in o.sbc_names:
                out[name] = entry
        return out

    # -- the loop ------------------------------------------------------------

    async def run(self) -> None:
        backoff = 1.0
        while True:
            self.gave_reading = False
            try:
                await self._session()
                backoff = 1.0
            except asyncio.CancelledError:
                raise
            except _NothingToMeter:
                self._set_all("not_metering", None)
                await asyncio.sleep(RECHECK_SECONDS)
                continue
            except Exception as e:  # noqa: BLE001 - reported, then retried
                if isinstance(e, (MissingExtraError, BrokenExtraError)):
                    self._set_all("missing_extra", str(e))
                    await asyncio.sleep(RECHECK_SECONDS)
                    continue
                if self.gave_reading:
                    backoff = 1.0
                cause = e.__cause__ if isinstance(e, _SessionLost) else e
                self._set_all("error", f"{type(cause).__name__}: {cause}")
                logger.warning(
                    "power poller: %s %s: %s; retrying in %.0fs",
                    self.device.plug_type,
                    self.device.address,
                    self.message,
                    backoff,
                )
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, MAX_BACKOFF_SECONDS)

    def _set_all(self, state: str, message: Optional[str]) -> None:
        """Set the device's state. An outlet found not to meter, or struck
        out, keeps that state (and its scheduler pause) through a lost
        session."""
        self.state, self.message = state, message
        self.outlet_state = {
            i: v
            for i, v in self.outlet_state.items()
            if v[0] == "not_metering" or self.strikes.get(i, 0) >= OUTLET_STRIKES
        }

    def _strike(self, index: int, started: float, error: Exception) -> None:
        """A read of ``index`` lost the session. The other outlets go before
        it next time; after OUTLET_STRIKES in a row it waits, longer each
        time. When every outlet that can be read has struck out the device
        is at fault, not they: none waits, and the reopening backoff paces
        the retries."""
        self.scheduler.done(index, started)
        self.refused.discard(index)
        self.strikes[index] = self.strikes.get(index, 0) + 1
        over = self.strikes[index] - OUTLET_STRIKES
        if over < 0:
            return
        self.outlet_state[index] = ("error", f"{type(error).__name__}: {error}")
        wait = min(OUTLET_BACKOFF_SECONDS * 2 ** min(over, 10), RECHECK_SECONDS)
        self.scheduler.pause(index, time.monotonic() + wait)
        if all(
            self.strikes.get(i, 0) >= OUTLET_STRIKES
            or i in self.refused
            or self.outlet_state.get(i, ("",))[0] == "not_metering"
            for i in self.device.outlets
        ):
            for i in self.strikes:
                self.scheduler.paused_until.pop(i, None)
                self.outlet_state.pop(i, None)
            self.strikes.clear()

    async def _session(self) -> None:
        try:
            if self.device.plug_type == "kasa":
                await self._kasa_session()
            else:
                await self._generic_session()
        except ImportError as e:
            # As KasaController._run_async reports it: not installed, or
            # installed but not importable.
            if is_missing(e, "kasa"):
                raise MissingExtraError("kasa") from e
            raise BrokenExtraError("kasa", e) from e

    async def _kasa_session(self) -> None:
        from labctl.power.kasa import (
            KasaController,
            _disconnect_quietly,
            query_iot_sysinfo,
        )

        ctl = KasaController(self.device.address, 1, timeout=QUERY_TIMEOUT)
        device = await _timed(ctl._discover())
        try:
            from kasa.iot import IotDevice

            if not isinstance(device, IotDevice):
                # A newer (SMART) device: read_power() reads it, a
                # connection each time.
                await _disconnect_quietly(device)
                device = None
                await self._generic_session()
                return
            sysinfo: dict = {}
            sysinfo_at = float("-inf")
            drawing: dict[int, bool] = {}

            async def read(index: int) -> PowerReading:
                nonlocal sysinfo_at
                outlet_ctl = KasaController(
                    self.device.address, index, timeout=QUERY_TIMEOUT
                )
                reading = await _timed(outlet_ctl._read_iot_meter(device, sysinfo))
                # The relay state comes from the sysinfo, up to
                # SYSINFO_SECONDS old. When the outlet starts or stops
                # drawing it may have just been switched: this reading's
                # state is unknown, and the sysinfo is re-read next.
                now_drawing = reading.watts >= DRAWING_WATTS
                was = drawing.get(index)
                drawing[index] = now_drawing
                if was is not None and was != now_drawing:
                    sysinfo_at = float("-inf")
                    reading = replace(reading, outlet_on=None)
                return reading

            async def refresh() -> None:
                nonlocal sysinfo, sysinfo_at
                info = await _timed(query_iot_sysinfo(device))
                if info is None:
                    raise RuntimeError("the device returned no sysinfo")
                sysinfo, sysinfo_at = info, time.monotonic()

            def refresh_due() -> bool:
                return time.monotonic() - sysinfo_at >= SYSINFO_SECONDS

            await self._poll(read, refresh, refresh_due, self.slot)
        finally:
            if device is not None:
                await _disconnect_quietly(device)

    async def _generic_session(self) -> None:
        from labctl.core.models import PlugType
        from labctl.power.base import get_controller

        plug_type = PlugType(self.device.plug_type)
        controllers: dict[int, Any] = {}

        async def read(index: int) -> PowerReading:
            ctl = controllers.get(index)
            if ctl is None:
                ctl = get_controller(plug_type, self.device.address, index)
                if not isinstance(ctl, PowerMeter):
                    raise MeteringNotSupportedError(
                        f"labctl can't read power from {plug_type.value} plugs"
                    )
                # One attempt: this loop reads again itself, and a retry
                # would hold up the device's other outlets.
                ctl.read_retries = 0
                controllers[index] = ctl
            try:
                executor = getattr(self.poller, "read_executor", None)
                return await asyncio.get_running_loop().run_in_executor(
                    executor, ctl.read_power
                )
            except (MeteringNotSupportedError, MissingExtraError, BrokenExtraError):
                raise  # RuntimeErrors too, but they keep their meaning
            except (RuntimeError, ValueError) as e:
                # A failure stays this outlet's: each read is its own
                # connection.
                raise _OutletFailed(str(e)) from e

        async def refresh() -> None:
            return None

        await self._poll(
            read,
            refresh,
            lambda: False,
            max(self.slot, 1.0 / GENERIC_MAX_HZ),
        )

    async def _poll(
        self,
        read: Callable[[int], Awaitable[PowerReading]],
        refresh: Callable[[], Awaitable[None]],
        refresh_due: Callable[[], bool],
        slot: float,
    ) -> None:
        """Read outlets in turn until cancelled or the session fails."""
        self.state, self.message = "sampling", None
        self.active_slot = slot
        while True:
            started = time.monotonic()
            if refresh_due():
                try:
                    await refresh()
                except asyncio.CancelledError:
                    raise
                except Exception as e:  # noqa: BLE001
                    raise _SessionLost() from e
                await asyncio.sleep(max(0.0, slot - (time.monotonic() - started)))
                continue
            outlets = sorted(self.device.outlets)
            watched = self.watched()
            for i in watched - self.was_watched:
                # A new watch: the outlet may have recovered, so try it now
                # rather than when its wait (10 min at most) is over.
                if i in self.strikes:
                    self.scheduler.paused_until.pop(i, None)
            self.was_watched = watched
            index = self.scheduler.pick(
                started, outlets, watched, self.strikes, self.gave_reading
            )
            if index is None:
                nxt = self.scheduler.next_due(outlets, watched)
                wait = 1.0 if nxt is None else nxt - started
                await asyncio.sleep(min(max(wait, 0.01), 1.0))
                continue
            try:
                reading = await read(index)
            except asyncio.CancelledError:
                raise
            except MeteringNotSupportedError as e:
                self.outlet_state[index] = ("not_metering", str(e))
                self.scheduler.pause(index, time.monotonic() + RECHECK_SECONDS)
                if all(
                    self.outlet_state.get(i, ("",))[0] == "not_metering"
                    for i in self.device.outlets
                ):
                    raise _NothingToMeter()
            except (MissingExtraError, BrokenExtraError, ImportError):
                raise  # the device's library: run() reports it
            except (RuntimeError, _OutletFailed) as e:
                # The device answered, but not with a reading (an outlet
                # out of range, a refusal): this outlet waits.
                wait = OUTLET_BACKOFF_SECONDS
                if isinstance(e, _OutletFailed):
                    self.strikes[index] = self.strikes.get(index, 0) + 1
                    if self.strikes[index] < OUTLET_STRIKES:
                        wait = GENERIC_RETRY_SECONDS  # it may be a hiccup
                else:
                    self.refused.add(index)
                if wait == OUTLET_BACKOFF_SECONDS:
                    cause = e.__cause__ if isinstance(e, _OutletFailed) else e
                    self.outlet_state[index] = ("error", str(cause or e))
                self.scheduler.pause(index, time.monotonic() + wait)
            except Exception as e:  # noqa: BLE001 - transport: reopen
                self._strike(index, started, e)
                raise _SessionLost() from e
            else:
                # Timed from the read's start, so the device's response
                # time (~150 ms on an HS300) isn't added to every period.
                self.scheduler.done(index, started)
                self.outlet_state.pop(index, None)
                self.strikes.pop(index, None)
                self.refused.discard(index)
                self.gave_reading = True
                outlet = self.device.outlets.get(index)
                if outlet is not None:
                    self.poller.collect(outlet, reading)
                    self.last_sample_at[index] = timeutil.iso(reading.measured_at)
            await asyncio.sleep(max(0.0, slot - (time.monotonic() - started)))


class _OutletFailed(Exception):
    """One outlet's read failed; the session is fine."""


class _NothingToMeter(Exception):
    """No outlet of the device meters: close its session until the
    recheck, rather than keep re-reading its sysinfo."""


async def _timed(awaitable: Awaitable[Any]) -> Any:
    return await asyncio.wait_for(awaitable, QUERY_TIMEOUT)


class PowerPoller:
    """The power poller (see the module doc): ``start()`` runs it on its
    own thread, ``stop()`` ends it."""

    def __init__(self, manager: "ResourceManager", config: "PowerSamplingConfig"):
        self.manager = manager
        self.config = config
        self.watched: set[int] = set()
        self.refused_by: Optional[str] = None
        self._lost = False  # another poller took the heartbeat row
        self._owned_at = timeutil.now()  # when this poller last held it
        self._dropped = 0  # readings dropped while the database refused them
        # Reads by read_power() block a thread each, for as long as a slow
        # device takes (bounded: kasa.KASA_CALL_SECONDS): their own pool,
        # so the heartbeat and store steps always get one.
        self.read_executor: Optional[ThreadPoolExecutor] = None
        self._buffer: list[tuple[int, PowerReading]] = []
        self._workers: dict[tuple[str, str], tuple[DeviceWorker, asyncio.Task]] = {}
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._started_at = timeutil.now()

    # -- thread ------------------------------------------------------------

    def start(self) -> None:
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._thread_main, name="labctl-power-poller", daemon=True
        )
        self._thread.start()

    def stop(self, timeout: float = 15.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)

    @property
    def is_alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def _thread_main(self) -> None:
        self.read_executor = ThreadPoolExecutor(
            max_workers=READ_THREADS, thread_name_prefix="labctl-power-read"
        )
        try:
            asyncio.run(self.run())
        except Exception:  # noqa: BLE001 - never take the daemon down
            logger.exception("power poller stopped on an error")
        finally:
            self.read_executor.shutdown(wait=False, cancel_futures=True)

    # -- readings ----------------------------------------------------------

    def collect(self, outlet: Outlet, reading: PowerReading) -> None:
        """Queue a reading for each board on the outlet."""
        for sbc_id in outlet.sbc_ids:
            self._buffer.append((sbc_id, reading))
        if len(self._buffer) > MAX_BUFFERED:
            dropped = len(self._buffer) - MAX_BUFFERED
            del self._buffer[:dropped]
            if not self._dropped:
                logger.warning(
                    "power poller: the database isn't taking readings; "
                    "dropping the oldest of %d held",
                    MAX_BUFFERED,
                )
            self._dropped += dropped

    # -- the loop ----------------------------------------------------------

    async def run(self) -> None:
        """Sample while this poller holds the heartbeat row; wait while
        another live poller does (a second one would store every reading
        twice)."""
        while not self._stop.is_set():
            if not await self._take_heartbeat():
                return  # stopped while waiting
            await self._sample()
            if self._lost:
                logger.error(
                    "power poller: another poller took over the heartbeat "
                    "(this one stalled?); waiting"
                )

    async def _take_heartbeat(self) -> bool:
        db = self.manager.db
        while not self._stop.is_set():
            self._started_at = timeutil.now()
            try:
                at = timeutil.now()
                if await asyncio.to_thread(
                    claim_heartbeat, db, self._started_at, self.status(), at
                ):
                    self._owned_at = at
                    self.refused_by = None
                    return True
                other = await asyncio.to_thread(other_poller_running, db)
            except Exception as e:  # noqa: BLE001 - the database may be busy
                logger.warning(
                    "power poller: can't claim the heartbeat (database): %s: %s",
                    type(e).__name__,
                    e,
                )
            else:
                # None: the holder's heartbeat went stale between the two
                # reads; the next claim takes it.
                if other and self.refused_by != other:
                    logger.error(
                        "power poller waiting: another is running (%s); only "
                        "one monitor daemon should sample power",
                        other,
                    )
                self.refused_by = other
            await self._pause(HEARTBEAT_SECONDS)
        return False

    async def _sample(self) -> None:
        db = self.manager.db
        self._lost = False
        logger.info(
            "power poller: every %.1fs, watched %.1f Hz, %.1f queries/s a device",
            self.config.sample_interval_seconds,
            self.config.watch_hz,
            self.config.strip_queries_per_second,
        )
        await self._step("plan", self._replan)
        next_plan = time.monotonic() + PLAN_SECONDS
        next_prune = 0.0
        # Its own task, so slow plan or store steps (each may wait out the
        # database's busy timeout) can't delay it past POLLER_STALE_SECONDS.
        beat_stop = asyncio.Event()
        beat = asyncio.create_task(self._heartbeat_loop(beat_stop))
        try:
            while not self._stop.is_set() and not self._lost:
                now = time.monotonic()
                if now >= next_plan:
                    next_plan = now + PLAN_SECONDS
                    await self._step("plan", self._replan)
                await self._step("watches", self._refresh_watches)
                await self._step("store", self._flush)
                if now >= next_prune:
                    next_prune = now + PRUNE_SECONDS
                    await self._step("prune", self._prune)
                await self._pause(FLUSH_SECONDS)
        finally:
            # Not cancelled: a claim already running in its thread would
            # still commit, after the row is cleared below. Let it finish.
            beat_stop.set()
            for _, task in self._workers.values():
                task.cancel()
            await asyncio.gather(
                beat, *(t for _, t in self._workers.values()), return_exceptions=True
            )
            self._workers.clear()
            if self._lost:
                self._drop_after_takeover()
            await self._step("store", self._flush)
            if not self._lost:
                await self._step(
                    "heartbeat", lambda: asyncio.to_thread(clear_heartbeat, db)
                )
            logger.info("power poller stopped")

    def _drop_after_takeover(self) -> None:
        """The other poller could claim the row only once this one's
        heartbeat was POLLER_STALE_SECONDS old: readings from before then
        are this poller's to store; later ones the other may have taken."""
        cutoff = self._owned_at + timedelta(seconds=POLLER_STALE_SECONDS)
        self._buffer = [(i, r) for i, r in self._buffer if r.measured_at <= cutoff]

    async def _heartbeat_loop(self, done: asyncio.Event) -> None:
        while not done.is_set() and not self._stop.is_set() and not self._lost:
            await self._step("heartbeat", self._heartbeat)
            try:
                await asyncio.wait_for(done.wait(), HEARTBEAT_SECONDS)
            except asyncio.TimeoutError:
                pass

    async def _pause(self, seconds: float) -> None:
        """Sleep, waking early when stopped."""
        end = time.monotonic() + seconds
        while not self._stop.is_set():
            left = end - time.monotonic()
            if left <= 0:
                return
            await asyncio.sleep(min(left, 0.1))

    async def _step(self, what: str, fn: Callable[[], Awaitable[Any]]) -> None:
        try:
            await fn()
        except Exception as e:  # noqa: BLE001 - retried next time round
            logger.warning("power poller: %s failed: %s: %s", what, type(e).__name__, e)

    async def _replan(self) -> None:
        plan = await asyncio.to_thread(build_plan, self.manager)
        for key in [k for k in self._workers if k not in plan]:
            _, task = self._workers.pop(key)
            task.cancel()
        for key, device in plan.items():
            if key in self._workers:
                self._workers[key][0].update(device)
            else:
                worker = DeviceWorker(self, device)
                self._workers[key] = (worker, asyncio.create_task(worker.run()))

    async def _refresh_watches(self) -> None:
        self.watched = await asyncio.to_thread(watched_sbc_ids, self.manager.db)

    async def _flush(self) -> None:
        if not self._buffer:
            return
        batch, self._buffer = self._buffer, []
        try:
            await asyncio.to_thread(insert_samples, self.manager.db, batch)
        except BaseException:
            self._buffer[:0] = batch  # keep them for the next try
            raise
        if self._dropped:
            logger.warning(
                "power poller: storing again; %d readings were dropped",
                self._dropped,
            )
            self._dropped = 0

    def status(self) -> dict[str, Any]:
        boards: dict[str, Any] = {}
        devices = {}
        for worker, _ in self._workers.values():
            boards.update(worker.board_states())
            devices[f"{worker.device.plug_type}:{worker.device.address}"] = {
                "state": worker.state,
                **({"message": worker.message} if worker.message else {}),
            }
        return {
            "boards": boards,
            "devices": devices,
            "config": {
                "sample_interval_seconds": self.config.sample_interval_seconds,
                "watch_hz": self.config.watch_hz,
                "strip_queries_per_second": self.config.strip_queries_per_second,
            },
        }

    async def _heartbeat(self) -> None:
        at = timeutil.now()
        owned = await asyncio.to_thread(
            claim_heartbeat, self.manager.db, self._started_at, self.status(), at
        )
        if owned:
            self._owned_at = at
        else:
            self._lost = True

    async def _prune(self) -> None:
        deleted = await asyncio.to_thread(
            prune_samples, self.manager.db, self.config.retention_days
        )
        if deleted:
            logger.info("power poller: pruned %d old samples", deleted)
