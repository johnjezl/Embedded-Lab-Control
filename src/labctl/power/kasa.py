"""
Kasa power controller.

Controls TP-Link Kasa smart plugs and power strips via python-kasa library.
Supports single-outlet plugs and multi-outlet strips (e.g., HS300, KP303, EP40).

Per-host state cache
====================

Each multi-outlet strip exposes one KLAP endpoint regardless of how
many outlets it has. Naively probing each outlet independently fans
out into N parallel KLAP handshakes against the same physical device,
which the strip rate-limits — observed in production as bursts of
``AuthenticationError`` against a single IP across all outlets in a
~3 ms window.

This module caches the *state* (channel → is_on) per host with a
short TTL and serializes refreshes through a per-host lock. The first
caller in a cycle pays the KLAP cost; concurrent callers on the same
host wait briefly and read from the cache. Writes invalidate.

Time limits (#104, D024)
========================

Every call (power_on, power_off, get_state, read_power) returns within
``KASA_CALL_SECONDS``, the wait for the per-host lock, every attempt and
the pauses between them included (a process's first call also imports
python-kasa, before that time starts). The exception is the "on" of a
power cycle, which may wait that long for another switch of the strip
first: giving up would leave the board off. An attempt (connect, read the device,
act) gets ``timeout + KASA_CONNECT_SECONDS`` at most. Reads are retried. A
switch command that may have reached the device is never repeated blindly:
the outlet is read first, and if that doesn't settle it the call raises
PowerOutcomeUnknownError with the state it read.
"""

import asyncio
import importlib
import logging
import sys
import threading
import time
import zoneinfo
from contextlib import contextmanager
from datetime import timezone
from functools import lru_cache, partial, wraps
from typing import Callable

from labctl.core import timeutil
from labctl.core.config import load_config
from labctl.extras import DIST_NAME, BrokenExtraError, MissingExtraError, is_missing
from labctl.power.base import (
    MeteringNotSupportedError,
    PowerController,
    PowerMeter,
    PowerOutcomeUnknownError,
    PowerReading,
    PowerState,
    finishing_cycle,
)
from labctl.power.bounded import GRACE_SECONDS, AttemptTimeout, run_bounded

logger = logging.getLogger(__name__)

#: The longest any one call takes, in seconds (see "Time limits" above). A
#: power cycle is two calls and its delay: 39 s at the default 3 s, and REST
#: reads the state after it (57 s), both within the 60 s that MCP clients
#: and HTTP proxies commonly allow. A cycle's "on" may first wait as long
#: again for another switch of the strip (_switch).
KASA_CALL_SECONDS = 18.0
#: An attempt's time limit is the controller's ``timeout`` plus this.
KASA_CONNECT_SECONDS = 3.0
#: The pause before another attempt.
KASA_RETRY_DELAY_SECONDS = 2
#: An attempt isn't started with less time than this left for it.
KASA_MIN_ATTEMPT_SECONDS = 2.0
#: Disconnecting may take this long; it runs inside run_bounded's grace.
KASA_DISCONNECT_SECONDS = 1.0
#: What a switch call keeps back to read the outlet if its command times out.
_READ_BACK_SECONDS = KASA_RETRY_DELAY_SECONDS + KASA_MIN_ATTEMPT_SECONDS + GRACE_SECONDS

#: How long a state read that timed out is remembered: longer than a call
#: takes, so a page visiting the boards of two dead strips in turn asks
#: each strip once.
KASA_TIMEOUT_MEMORY_SECONDS = 30.0


# ---------------------------------------------------------------------------
# Per-host state cache
# ---------------------------------------------------------------------------

# Default TTL for cached states. Tuned to span a single monitor
# `check_all` parallel batch (typically completes in <1 s) without
# letting external state changes go unnoticed for long. CLI/MCP fresh
# processes start with empty caches, so this only matters within the
# daemon and within long-running web requests.
KASA_STATE_TTL_SECONDS = 5.0


# Who gets the per-host lock first: a higher one.
_READ, _SWITCH, _CYCLE_ON = range(3)


class _HostLock:
    """The per-host lock. A switch goes before reads: while it waits, it
    cancels the attempt of the read that holds the lock. The "on" of a
    power cycle goes before other switches: without it the board stays
    off."""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._held = False
        self._waiting = [0, 0, 0]  # by rank
        self._cancel: Callable[[], None] | None = None

    def acquire(self, timeout: float, rank: int = _READ) -> bool:
        with self._cond:
            self._waiting[rank] += 1
            if rank > _READ and self._cancel is not None:
                self._cancel()
            try:
                free = self._cond.wait_for(
                    lambda: not self._held and not any(self._waiting[rank + 1 :]),
                    timeout,
                )
                if free:
                    self._held = True
                return free
            finally:
                self._waiting[rank] -= 1
                self._cond.notify_all()

    def release(self) -> None:
        with self._cond:
            self._held = False
            self._cond.notify_all()

    @property
    def switch_waiting(self) -> bool:
        with self._cond:
            return any(self._waiting[_SWITCH:])

    def set_cancel(self, cancel: Callable[[], None] | None) -> None:
        """What cancels the holder's attempt, if a switch may do so."""
        with self._cond:
            self._cancel = cancel
            if cancel is not None and any(self._waiting[_SWITCH:]):
                cancel()


_kasa_state_cache: dict[str, tuple[float, dict[int, bool]]] = {}
_kasa_host_locks: dict[str, _HostLock] = {}
_kasa_cache_meta_lock = threading.Lock()
# host -> (when, message) of a state read that timed out, so a page or a
# health check asking for each outlet of a strip that doesn't answer waits
# for it once, not once per outlet.
_kasa_read_timeouts: dict[str, tuple[float, str]] = {}


def _get_host_lock(host: str) -> _HostLock:
    """Return (lazily creating) the per-host serialization lock."""
    with _kasa_cache_meta_lock:
        lock = _kasa_host_locks.get(host)
        if lock is None:
            lock = _HostLock()
            _kasa_host_locks[host] = lock
        return lock


def _read_cached_state(host: str, channel: int) -> bool | None:
    """Return cached is_on for (host, channel), or None if missing/stale."""
    with _kasa_cache_meta_lock:
        entry = _kasa_state_cache.get(host)
        if entry is None:
            return None
        cached_at, states = entry
        if time.monotonic() - cached_at > KASA_STATE_TTL_SECONDS:
            return None
        return states.get(channel)


def _store_host_state(host: str, states: dict[int, bool]) -> None:
    with _kasa_cache_meta_lock:
        _kasa_state_cache[host] = (time.monotonic(), dict(states))
        _kasa_read_timeouts.pop(host, None)


def _raise_recent_timeout(host: str) -> None:
    """Raise the host's last read timeout again while it is fresh."""
    with _kasa_cache_meta_lock:
        entry = _kasa_read_timeouts.get(host)
        if entry is None:
            return
        age = time.monotonic() - entry[0]
        if age > KASA_TIMEOUT_MEMORY_SECONDS:
            del _kasa_read_timeouts[host]
            return
    raise RuntimeError(f"{entry[1]} ({age:.0f} s ago; not asked again yet)")


def _invalidate_host(host: str) -> None:
    """Drop the cache entry for a host so the next read refreshes."""
    with _kasa_cache_meta_lock:
        _kasa_state_cache.pop(host, None)
        _kasa_read_timeouts.pop(host, None)


def _clear_kasa_caches() -> None:
    """Reset all per-host caches. Test-only entry point."""
    with _kasa_cache_meta_lock:
        _kasa_state_cache.clear()
        _kasa_host_locks.clear()
        _kasa_read_timeouts.clear()
    with _zone_fallback_lock:  # the fallback's hook adds to it under this
        _zones_reported.clear()


# First python-kasa release that uses KLAP v2 for IOT devices whose
# discovery reports login version 2 (e.g. HS300 firmware 1.1.2); older
# releases always use KLAP v1 and fail those devices' handshake.
KASA_KLAP_V2_VERSION = (0, 12)


def _klap_v2_hint() -> str:
    """Hint appended to an AuthenticationError from python-kasa < 0.12."""
    try:
        from importlib.metadata import version

        installed = version("python-kasa")
        major_minor = tuple(int(p) for p in installed.split(".")[:2])
    except Exception:
        return ""
    if major_minor >= KASA_KLAP_V2_VERSION:
        return ""
    return (
        f" (python-kasa {installed} can't authenticate to devices on KLAP "
        "login version 2, e.g. HS300 firmware 1.1.2; if the credentials are "
        "correct, upgrade to python-kasa >= 0.12, which needs Python >= 3.11)"
    )


# The time zone fallback for python-kasa's IOT Time module (#76).
#
# Every refresh of an IOT device (plugs and strips such as the HS300)
# loads the device's time zone by name (time zone index 6 is PST8PDT). On
# a host without that zone's data (Ubuntu 24.04+ moved the legacy names to
# tzdata-legacy; no tzdata package) python-kasa before 0.11 fails the whole
# refresh with ZoneInfoNotFoundError, so labctl could neither read nor
# switch the outlets. 0.11 and later fall back themselves (to a zone with
# the device's UTC offset), as the smart and camera Time modules always
# did. labctl never reads the device's clock, so for releases without the
# fallback the refresh goes on with the clock's zone as UTC, what python-
# kasa assumes before its first refresh.

_zone_fallback_lock = threading.Lock()
_zone_fallback_done = False
_zones_reported: set = set()


def _zone_detail(error: Exception) -> str:
    """A ZoneInfoNotFoundError's text: a KeyError's str() quotes it."""
    return str(error.args[0]) if error.args else str(error)


def _hook_falls_back(hook) -> bool:
    """Whether python-kasa's IOT Time post-update hook handles a missing
    zone itself: in the releases that do (0.11+) its code refers to
    ZoneInfoNotFoundError (the names its bytecode looks up, so no source
    is needed); in 0.7.7 and 0.10.x it doesn't. The hook itself, not its
    module, which could import the name for something else. (A hook that
    named the error only to raise it would count too; python-kasa's get
    it from the lookup they call.) Misjudging a hook that does catch it
    only wraps a step that never raises it."""
    code = getattr(hook, "__code__", None)
    return code is not None and "ZoneInfoNotFoundError" in code.co_names


def _tolerate_missing_device_zone() -> None:
    """Give python-kasa's IOT Time module the missing-zone fallback when
    it lacks one (see above). Done once per process, before the first
    discovery; a python-kasa that is missing, already falls back, or
    doesn't have the hook and attribute this relies on is left alone."""
    global _zone_fallback_done
    if _zone_fallback_done:  # every Kasa call comes here: no lock once done
        return
    with _zone_fallback_lock:
        if _zone_fallback_done:
            return
        try:
            _install_zone_fallback()
        finally:
            # Only now: a caller seeing the flag (without the lock) must
            # find the patch in place, or decided against.
            _zone_fallback_done = True


def _install_zone_fallback() -> None:
    """The work of _tolerate_missing_device_zone, under its lock."""
    try:
        time_module = importlib.import_module("kasa.iot.modules.time")
        Time = time_module.Time
    except Exception:  # missing or unexpected python-kasa: leave it
        logger.debug("Kasa time zone fallback not applied", exc_info=True)
        return
    original = vars(Time).get("_post_update_hook")
    if not callable(original) or "_timezone" not in vars(Time):
        logger.debug(
            "Kasa time zone fallback not applied: python-kasa's Time "
            "module doesn't look as expected"
        )
        return
    if _hook_falls_back(original):
        return

    @wraps(original)
    async def _post_update_hook(self, *args, **kwargs):
        try:
            await original(self, *args, **kwargs)
        except zoneinfo.ZoneInfoNotFoundError as e:
            self._timezone = timezone.utc
            detail = _zone_detail(e)
            host = getattr(getattr(self, "_device", None), "host", "?")
            with _zone_fallback_lock:  # once per device and zone
                first = (host, detail) not in _zones_reported
                _zones_reported.add((host, detail))
            (logger.info if first else logger.debug)(
                "Kasa device %s: its time zone can't be loaded on this "
                "host (%s); using UTC for the device's clock, which "
                "labctl doesn't use. To give it the zone, install the "
                "Python tzdata package (%s -m pip install tzdata) or, on "
                "Debian/Ubuntu, the system package tzdata-legacy",
                host,
                detail,
                sys.executable or "python3",
            )

    _post_update_hook._labctl_original = original
    Time._post_update_hook = _post_update_hook


def _undo_zone_fallback() -> None:
    """Restore python-kasa's Time module and forget the fallback (tests:
    the wrapper is process-wide, and must not outlive the test that made
    it)."""
    global _zone_fallback_done
    with _zone_fallback_lock:
        _zone_fallback_done = False
        _zones_reported.clear()
        time_module = sys.modules.get("kasa.iot.modules.time")
        Time = getattr(time_module, "Time", None)
        hook = vars(Time).get("_post_update_hook") if Time is not None else None
        original = getattr(hook, "_labctl_original", None)
        if original is not None:
            Time._post_update_hook = original


@lru_cache(maxsize=1)
def _get_cached_kasa_credentials():
    """Load Kasa credentials once per process.

    A missing python-kasa raises ModuleNotFoundError instead of returning
    None: lru_cache doesn't cache exceptions, so the outcome isn't fixed
    for the life of the process.
    """
    try:
        from kasa import Credentials

        config = load_config()
        if config.kasa.username and config.kasa.password:
            logger.debug("Loaded Kasa credentials for user: %s", config.kasa.username)
            return Credentials(config.kasa.username, config.kasa.password)
        logger.debug("No Kasa credentials configured")
    except Exception as e:
        if isinstance(e, ImportError) and is_missing(e, "kasa"):
            raise
        logger.warning("Failed to load Kasa credentials: %s", e)
    return None


def _missing_zone_message(action: str, address: str, error: Exception) -> str:
    """python-kasa 0.7.7 (Python 3.10) loads the device's time zone by a
    legacy name such as PST8PDT. Hosts without those names (Ubuntu 24.04+
    moved them to tzdata-legacy) need the tzdata package, which the [kasa]
    extra installs on 3.10; an install made before it did may lack it. A
    host with no time zone database at all needs it on any Python.

    The hint installs tzdata alone: reinstalling labctl with the extra
    would replace a checkout install (as the service scripts make) with
    the PyPI release, and on 3.11+ the extra doesn't include tzdata. It
    names the interpreter running labctl (a service venv, say): a bare
    ``pip`` may be another Python's, or refuse (PEP 668). A service venv
    belongs to root, hence the note on who runs it."""
    detail = _zone_detail(error)
    python = sys.executable or "python3"
    return (
        f"Kasa {action} failed for {address}: this system has no time zone "
        f"data for the device's zone ({detail}). Install the tzdata package "
        f"into labctl's environment, as its owner (e.g. with sudo): "
        f"{python} -m pip install tzdata "
        f"(pipx: pipx inject {DIST_NAME} tzdata)"
    )


class _AttemptsFailed(RuntimeError):
    """Every attempt failed; ``__cause__`` is the last error.
    ``no_answer``: one that had its full time limit timed out (a shortened
    one says little: a slow device may need longer)."""

    no_answer = False


class _Preempted(Exception):
    """A read stopped because a switch is waiting for the host lock."""


class _SwitchLog:
    """Whether a switch call's command may have reached the device, shared
    by its attempts. Locked: an attempt left behind on a stuck thread must
    not send after the call has reported that nothing was sent."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._closed = False
        self.sent = False

    def sending(self) -> None:
        """Call just before the command is sent."""
        with self._lock:
            if self._closed:
                raise TimeoutError("the call this attempt belongs to has ended")
            self.sent = True

    def close(self) -> None:
        with self._lock:
            self._closed = True


class KasaController(PowerController, PowerMeter):
    """
    Power controller for TP-Link Kasa devices.

    Requires python-kasa (the [kasa] extra).

    Supports both single plugs (HS103, EP10, etc.) and multi-outlet
    power strips (HS300, KP303, EP40, etc.). For strips, use plug_index
    to select the specific outlet (1-based).

    Newer Kasa devices using the KLAP protocol require TP-Link cloud
    account credentials. Configure these in config.yaml under the
    'kasa' section.

    Devices with an energy meter (HS300 outlets, KP115, EP25, ...) also
    report power (read_power, #94); the others raise
    MeteringNotSupportedError.
    """

    def _load_credentials(self):
        """Load Kasa credentials from config, returning Credentials or None."""
        try:
            return _get_cached_kasa_credentials()
        except ModuleNotFoundError:
            # python-kasa is missing; _run_async reports the [kasa] extra.
            return None

    async def _discover(self):
        """Discover the device at self.address (handshake, no update).

        The caller must disconnect the returned device.
        """
        from kasa import Discover

        _tolerate_missing_device_zone()
        credentials = self._load_credentials()
        kwargs = {"host": self.address}
        if credentials:
            kwargs["credentials"] = credentials

        logger.debug("Discovering Kasa device at %s", self.address)
        return await Discover.discover_single(**kwargs)

    async def _discover_and_update(self, device=None):
        """Discover the device at self.address and fetch its state.

        Discovery over KLAP (UDP 20002) types an IOT device by its family
        alone: ``IOT.SMARTPLUGSWITCH`` becomes ``IotPlug``, so a strip
        that no longer answers legacy discovery (HS300 firmware 1.1.2
        closed port 9999) comes back as a plug without children. For IOT
        devices this does what python-kasa's own ``connect`` does: query
        the sysinfo, let ``get_device_class_from_sys_info`` pick the
        class, and rebuild the device as that class on the same protocol
        (same session, no new handshake) when discovery picked another.

        ``device`` is one already discovered (by _discover); without it,
        this discovers. The caller must disconnect the returned device; on
        failure (including cancellation) it is disconnected here.
        """
        if device is None:
            # First: its `from kasa import Discover` is what reports a
            # broken python-kasa as broken (BrokenExtraError) rather than
            # missing, which a submodule import would.
            device = await self._discover()

        try:
            from kasa.device_factory import (
                GET_SYSINFO_QUERY,
                get_device_class_from_sys_info,
            )
            from kasa.iot import IotDevice

            # Legacy discovery (port 9999) already returns the sysinfo and
            # picks the class from it; only KLAP discovery needs the query.
            discovery_info = getattr(device, "_discovery_info", None) or {}
            from_sysinfo = bool(discovery_info.get("system", {}).get("get_sysinfo"))
            if isinstance(device, IotDevice) and not from_sysinfo:
                info = await device.protocol.query(GET_SYSINFO_QUERY)
                device_class = get_device_class_from_sys_info(info)
                if type(device) is not device_class:
                    logger.debug(
                        "Kasa device at %s discovered as %s; using %s",
                        self.address,
                        type(device).__name__,
                        device_class.__name__,
                    )
                    device = device_class(self.address, protocol=device.protocol)
                    device.update_from_discover_info(info)
            logger.debug(
                "Updating device state for %s (%s)", self.address, device.alias
            )
            await device.update()
        except BaseException:
            await _disconnect_quietly(device)
            raise
        return device

    async def _get_device(self, device=None):
        """
        Connect to device and return (root_device, target) tuple.

        root_device is the top-level device (needed for disconnect cleanup).
        target is the specific outlet to control — either the root device
        itself (for single plugs) or a child device (for strip outlets).

        On failure, ensures the device is disconnected before raising.
        """
        device = await self._discover_and_update(device)

        if device.children:
            idx = self.plug_index - 1  # Convert 1-based to 0-based
            if idx < 0 or idx >= len(device.children):
                await _disconnect_quietly(device)
                raise RuntimeError(
                    f"Outlet index {self.plug_index} out of range "
                    f"(device has {len(device.children)} outlets)"
                )
            target = device.children[idx]
            logger.debug(
                "Selected outlet %d (%s) on strip %s",
                self.plug_index,
                target.alias,
                device.alias,
            )
            return device, target

        # No outlets: only index 1 (or the legacy 0) means the device
        # itself. Anything else is a misconfiguration or a strip that
        # wasn't recognised; switching the root would switch every outlet.
        if self.plug_index > 1:
            await _disconnect_quietly(device)
            raise RuntimeError(
                f"Outlet index {self.plug_index} given, but the Kasa device "
                f"at {self.address} reports no outlets"
            )
        return device, device

    def _attempt_seconds(self, deadline: float, reserve: float = 0.0) -> float:
        """The time limit for an attempt started now: less than
        KASA_MIN_ATTEMPT_SECONDS means there is no time for one."""
        left = deadline - time.monotonic() - reserve - GRACE_SECONDS
        return min(self.timeout + KASA_CONNECT_SECONDS, left)

    @contextmanager
    def _host_lock(self, action: str, deadline: float, need: float, rank: int = _READ):
        """Hold the per-host lock, waiting for it until ``need`` seconds
        before ``deadline``."""
        started = time.monotonic()
        lock = _get_host_lock(self.address)
        if not lock.acquire(max(0.0, deadline - started - need), rank):
            msg = (
                f"Kasa {action} failed for {self.address} [{self.plug_index}]: "
                "other labctl calls to the device had not finished after "
                f"{time.monotonic() - started:.1f} s; gave up, nothing was sent"
            )
            logger.error(msg)
            raise RuntimeError(msg)
        try:
            yield
        finally:
            lock.release()

    def _read_locked(self, action: str, deadline: float, need: float, read):
        """``read()`` under the host lock; if it stopped for a switch, again
        once that is done."""
        while True:
            with self._host_lock(action, deadline, need):
                try:
                    return read()
                except _Preempted:
                    logger.debug(
                        "Kasa %s for %s[%d]: stopped to let a switch go first",
                        action,
                        self.address,
                        self.plug_index,
                    )

    def _run_async(
        self,
        coro_factory,
        action: str,
        retries: int = 2,
        *,
        deadline: float | None = None,
        switch: _SwitchLog | None = None,
        lock: _HostLock | None = None,
    ):
        """
        Execute an async coro factory with a time limit, retry and logging.

        The *factory* pattern (rather than passing the coro directly)
        ensures each retry attempt creates a fresh awaitable — async
        coros are single-shot.

        Each attempt runs under run_bounded: cancelled at its limit, its
        cleanup run, and the caller back on time even if it is stuck. No
        attempt starts that couldn't end by ``deadline`` (default:
        KASA_CALL_SECONDS from now).

        Retries on timeouts and authentication / transient errors (e.g. a
        strip refusing a burst of concurrent handshakes). An authentication
        error that persists with python-kasa < 0.12 is usually the
        device needing KLAP v2, which no retry fixes; the final error
        says so (see _klap_v2_hint). Not retried: a RuntimeError before
        anything was sent; an attempt whose thread is stuck (the next
        would be too); and, for a switch call (``switch``), a timeout once
        the command was sent: the device may still be working on it.

        ``lock``, for a read: the host lock its caller holds. _Preempted is
        raised when a switch is waiting for it.

        Logging policy:
          - Retry attempts log at WARNING so they show in default
            (INFO) logs without enabling debug.
          - A successful retry logs at INFO so the recovery is visible.
          - Final failure logs at ERROR (in addition to raising), so
            the full attempt history is captured even when the caller
            only surfaces the exception text. (_switch logs it instead
            when the command was sent: the outlet's state decides.)
        """
        if deadline is None:
            deadline = time.monotonic() + KASA_CALL_SECONDS
        reserve = _READ_BACK_SECONDS if switch is not None else 0.0
        last_error: Exception | None = None
        timeouts: list[str] = []
        no_answer = False
        total_attempts = 1 + retries
        made = 0
        while made < total_attempts:
            seconds = self._attempt_seconds(deadline, reserve)
            if seconds < KASA_MIN_ATTEMPT_SECONDS:
                break
            made += 1
            started = time.monotonic()
            try:
                result = run_bounded(
                    coro_factory,
                    seconds,
                    key=self.address,
                    on_start=lock.set_cancel if lock is not None else None,
                )
                if made > 1:
                    logger.info(
                        "Kasa %s for %s[%d] succeeded on attempt %d/%d",
                        action,
                        self.address,
                        self.plug_index,
                        made,
                        total_attempts,
                    )
                return result
            except ImportError as e:
                if not is_missing(e, "kasa"):
                    raise BrokenExtraError("kasa", e) from e
                raise MissingExtraError("kasa") from e
            except zoneinfo.ZoneInfoNotFoundError as e:
                # No retry helps: the host lacks the zone python-kasa asked
                # for (see _missing_zone_message).
                msg = _missing_zone_message(action, self.address, e)
                logger.error(msg)
                raise RuntimeError(msg) from e
            except Exception as e:
                stuck = isinstance(e, AttemptTimeout) and e.stuck
                if lock is not None and lock.switch_waiting and not stuck:
                    raise _Preempted() from e
                sent = switch is not None and switch.sent
                if isinstance(e, RuntimeError) and not sent:
                    raise
                last_error = e
                timed_out = _is_timeout(e)
                if timed_out:
                    if seconds >= self.timeout + KASA_CONNECT_SECONDS:
                        no_answer = True
                    took = (
                        e.seconds
                        if isinstance(e, AttemptTimeout)
                        else time.monotonic() - started
                    )
                    timeouts.append(
                        f"attempt {made} of {total_attempts} timed out after "
                        f"{took:.1f} s" + (" and is stuck" if stuck else "")
                    )
                if stuck or (sent and timed_out) or made == total_attempts:
                    break
                after_pause = deadline - KASA_RETRY_DELAY_SECONDS
                next_seconds = self._attempt_seconds(after_pause, reserve)
                if next_seconds < KASA_MIN_ATTEMPT_SECONDS:
                    break
                logger.warning(
                    "Kasa %s attempt %d/%d failed for %s[%d]: "
                    "%s: %s — retrying in %ds",
                    action,
                    made,
                    total_attempts,
                    self.address,
                    self.plug_index,
                    _error_name(e),
                    e,
                    KASA_RETRY_DELAY_SECONDS,
                )
                time.sleep(KASA_RETRY_DELAY_SECONDS)
                if lock is not None and lock.switch_waiting:
                    raise _Preempted() from e
            finally:
                if lock is not None:
                    lock.set_cancel(None)

        if last_error is None:
            raise RuntimeError(
                f"Kasa {action} failed for {self.address} [{self.plug_index}]: "
                "no time was left for an attempt; nothing was sent"
            )
        error_type = _error_name(last_error)
        msg = (
            f"Kasa {action} failed for {self.address} "
            f"[{self.plug_index}] after {made} attempt{'s' if made > 1 else ''}: "
            f"{error_type}: {last_error}"
        )
        if timeouts:
            msg += f" ({'; '.join(timeouts)})"
        if error_type == "AuthenticationError" and self._load_credentials():
            msg += _klap_v2_hint()
        if switch is not None:
            switch.close()
            if switch.sent:
                raise _AttemptsFailed(msg) from last_error
            msg += "; the switch command was not sent"
        logger.error(msg)
        failed = _AttemptsFailed(msg)
        failed.no_answer = no_answer
        raise failed from last_error

    def _run(self, coro_func, action: str, retries: int = 2, **limits):
        """Per-outlet flow used by writes — discovers, runs, disconnects."""

        def factory():
            async def go():
                device, target = await self._get_device()
                try:
                    return await coro_func(device, target)
                finally:
                    await _end_attempt(device)

            return go()

        return self._run_async(factory, action, retries, **limits)

    def _fetch_all_outlet_states(
        self, deadline: float | None = None
    ) -> dict[int, bool]:
        """Discover device, update once, return is_on for every outlet.

        One KLAP handshake covers every child outlet — caller stores
        the result in the host cache so subsequent get_state() calls
        on sibling outlets hit the cache instead of re-handshaking.
        """

        def factory():
            async def go():
                device = await self._discover_and_update()
                try:
                    states: dict[int, bool] = {}
                    if device.children:
                        for i, child in enumerate(device.children, start=1):
                            states[i] = bool(child.is_on)
                    else:
                        states[1] = bool(device.is_on)
                    return states
                finally:
                    await _end_attempt(device)

            return go()

        return self._run_async(
            factory,
            "get_state",
            retries=2,
            deadline=deadline,
            lock=_get_host_lock(self.address),
        )

    def power_on(self) -> bool:
        """Turn power on (see _switch)."""
        return self._switch(True)

    def power_off(self) -> bool:
        """Turn power off (see _switch)."""
        return self._switch(False)

    def _switch(self, on: bool) -> bool:
        """Switch the outlet, and return True once it is known to be in the
        wanted state: the device accepted the command, or a command whose
        answer was lost turns out to have worked.

        Once a command may have reached the device, nothing is repeated
        before the outlet has been read (each attempt reads it on
        connecting), and after a timeout nothing is repeated at all.

        Raises:
            PowerOutcomeUnknownError: the command was sent, and the outlet
                isn't (or can't be read as) in the wanted state.
            RuntimeError: it failed; nothing was sent.
        """
        action = "power_on" if on else "power_off"
        logger.debug("Kasa %s: %s[%d]", action, self.address, self.plug_index)
        _preload_kasa()
        deadline = time.monotonic() + KASA_CALL_SECONDS
        log = _SwitchLog()

        async def switch(device, target):
            if log.sent and bool(target.is_on) == on:
                logger.info(
                    "Kasa %s for %s[%d]: an earlier attempt's command worked",
                    action,
                    self.address,
                    self.plug_index,
                )
                return True
            _send_once(target)
            log.sending()
            await (target.turn_on() if on else target.turn_off())
            logger.debug("%s sent to %s[%d]", action, self.address, self.plug_index)
            return True

        # Serialize with concurrent reads on the same host (which stop for
        # it) and invalidate so the next get_state() reflects the change.
        need = KASA_MIN_ATTEMPT_SECONDS + GRACE_SECONDS + _READ_BACK_SECONDS
        rank = _SWITCH
        if on and finishing_cycle():
            # Giving up would leave the board off: wait as long as the call
            # ahead may take, and have the full time after it.
            rank, need = _CYCLE_ON, 0.0
        with self._host_lock(action, deadline, need, rank):
            if rank == _CYCLE_ON:
                deadline = time.monotonic() + KASA_CALL_SECONDS
            try:
                return self._run(switch, action, deadline=deadline, switch=log)
            except RuntimeError as e:
                if not log.sent:
                    raise
                failure = e
                state = self._read_back(deadline)
            finally:
                _invalidate_host(self.address)

        wanted = PowerState.ON if on else PowerState.OFF
        if state == wanted:
            logger.warning(
                "%s; the outlet reads %s, so the command worked",
                failure,
                state.value,
            )
            return True
        if state == PowerState.UNKNOWN:
            now = "the outlet could not be read afterwards"
        else:
            now = f"the outlet now reads {state.value}, but may still change"
        msg = (
            f"{failure}. The outcome is unknown: the switch command was sent, "
            f"and {now}. Check the power state before switching again"
        )
        logger.error(msg)
        raise PowerOutcomeUnknownError(msg, state) from failure

    def _read_back(self, deadline: float) -> PowerState:
        """The outlet's state after a switch that didn't answer, from one
        attempt; UNKNOWN if that fails. The caller holds the host lock."""
        time.sleep(KASA_RETRY_DELAY_SECONDS)
        seconds = self._attempt_seconds(deadline)
        if seconds < KASA_MIN_ATTEMPT_SECONDS:
            return PowerState.UNKNOWN

        async def read():
            device, target = await self._get_device()
            try:
                return bool(target.is_on)
            finally:
                await _end_attempt(device)

        try:
            is_on = run_bounded(read, seconds, key=self.address)
        except Exception as e:  # noqa: BLE001 - reported as unknown
            logger.warning(
                "Kasa %s[%d]: reading the outlet after a failed switch "
                "failed: %s: %s",
                self.address,
                self.plug_index,
                _error_name(e),
                e,
            )
            return PowerState.UNKNOWN
        return PowerState.ON if is_on else PowerState.OFF

    def get_state(self) -> PowerState:
        """Get current power state, using the per-host cache when fresh.

        Concurrent callers on the same host serialize through a per-host
        lock so the strip sees one KLAP handshake per cache window
        instead of one per outlet. This eliminates the parallel-handshake
        contention that the strip rate-limits as auth failures.

        A read that timed out is remembered for KASA_TIMEOUT_MEMORY_SECONDS:
        asking again within that time raises the same error at once, unless
        read_power or a switch call reached the device meanwhile.
        """
        logger.debug("Kasa get_state: %s[%d]", self.address, self.plug_index)

        cached = _read_cached_state(self.address, self.plug_index)
        if cached is not None:
            return PowerState.ON if cached else PowerState.OFF
        _raise_recent_timeout(self.address)

        _preload_kasa()
        deadline = time.monotonic() + KASA_CALL_SECONDS

        def read() -> dict[int, bool]:
            # Double-check after acquiring the lock — another caller may
            # have just populated the cache while we were waiting.
            cached = _read_cached_state(self.address, self.plug_index)
            if cached is not None:
                return {self.plug_index: cached}
            _raise_recent_timeout(self.address)

            try:
                states = self._fetch_all_outlet_states(deadline)
            except _AttemptsFailed as e:
                if e.no_answer and _is_timeout(e.__cause__):
                    with _kasa_cache_meta_lock:
                        _kasa_read_timeouts[self.address] = (time.monotonic(), str(e))
                raise
            _store_host_state(self.address, states)
            return states

        # Wait to the end, though no attempt would fit by then: the call
        # ahead usually fills the cache.
        states = self._read_locked("get_state", deadline, 0.0, read)
        is_on = states.get(self.plug_index)
        if is_on is None:
            return PowerState.UNKNOWN
        return PowerState.ON if is_on else PowerState.OFF

    def read_power(self) -> PowerReading:
        """Read the outlet's energy meter now.

        Each read connects afresh, as a switch does (discovery and a KLAP
        handshake), so it is for spot checks; part 2's poller (D017) keeps
        one session open instead. On an IOT device (HS300, KP115, HS110:
        the Kasa plugs that meter) it then asks for exactly what it needs:
        the
        sysinfo (which outlets exist, whether the device meters, the
        outlet's relay state) and ``emeter.get_realtime`` for the one
        outlet. A full ``update()`` would cost a strip one request per
        outlet plus usage statistics, out of the ~6 queries a second an
        HS300 serves over one open session to switching and reads together
        (D017). Newer
        (SMART) devices are read through python-kasa's Energy module.

        The reading is the meter's latest (an HS300 refreshes about every
        0.3 s); ``measured_at`` is when the read completed.

        Raises:
            MeteringNotSupportedError: the device has no energy meter.
            RuntimeError: the read failed (after the usual retries).
        """
        logger.debug("Kasa read_power: %s[%d]", self.address, self.plug_index)

        def factory():
            async def go():
                # Discover first, as _discover_and_update does: its import
                # reports a broken python-kasa as broken, not missing.
                device = await self._discover()
                try:
                    from kasa.iot import IotDevice

                    is_iot = isinstance(device, IotDevice)
                except BaseException:
                    await _disconnect_quietly(device)
                    raise
                if is_iot:
                    try:
                        return await self._read_iot_meter(device)
                    finally:
                        await _end_attempt(device)
                root, target = await self._get_device(device)
                try:
                    return self._reading_from_module(root, target)
                finally:
                    await _end_attempt(root)

            return go()

        # Serialized with switching and state reads on the same host in
        # this process, so a read never adds a concurrent handshake there.
        # (The lock is per process: another labctl process can still switch
        # the strip meanwhile, as two processes' switches can.)
        _preload_kasa()
        deadline = time.monotonic() + KASA_CALL_SECONDS

        def read() -> PowerReading:
            # One retry, not two (read_retries): a read holds this lock
            # while it retries, and a reading is cheap to ask for again.
            return self._run_async(
                factory,
                "read_power",
                retries=self.read_retries,
                deadline=deadline,
                lock=_get_host_lock(self.address),
            )

        need = KASA_MIN_ATTEMPT_SECONDS + GRACE_SECONDS
        reading = self._read_locked("read_power", deadline, need, read)
        with _kasa_cache_meta_lock:  # the device answers again
            _kasa_read_timeouts.pop(self.address, None)
        return reading

    async def _read_iot_meter(self, device, sysinfo=None) -> PowerReading:
        """read_power for an IOT device: sysinfo, then the outlet's
        realtime reading (a ``context.child_ids`` request for a strip
        outlet: the device answers for the first id only, so one outlet
        per request).

        The sysinfo is queried (unless the caller passes one it queried
        itself: the power poller), never taken from discovery: the lab's
        HS300 (firmware 1.1.2) lists its outlets in discovery with short
        ids ("00".."05") that it then refuses in a ``child_ids`` context
        ("entry not exist"); the queried sysinfo has the full ids. A
        response without the expected shape raises
        RuntimeError, which the retry loop doesn't retry: a malformed
        answer comes back the same, and a retry would hold the strip's
        lock for nothing. A device that lists ``ENE`` but refuses the
        emeter module (err_code -1, "module not support") or its realtime
        method (-2, "member not support") raises MeteringNotSupportedError.
        """
        from kasa.emeterstatus import EmeterStatus

        where = f"The Kasa device at {self.address} [{self.plug_index}]"
        if sysinfo is None:
            sysinfo = await query_iot_sysinfo(device)
        if sysinfo is None:
            raise RuntimeError(f"{where} returned no sysinfo")
        model = sysinfo.get("model", "unknown model")
        if "ENE" not in str(sysinfo.get("feature", "")).split(":"):
            raise MeteringNotSupportedError(
                f"The Kasa device at {self.address} ({model}) has no energy "
                "meter, so this outlet can't be metered"
            )
        request: dict = {"emeter": {"get_realtime": {}}}
        children = sysinfo.get("children") or []
        if not isinstance(children, list):
            raise RuntimeError(f"{where} returned a malformed outlet list")
        if children:
            idx = self.plug_index - 1
            if idx < 0 or idx >= len(children):
                raise RuntimeError(
                    f"Outlet index {self.plug_index} out of range "
                    f"(device has {len(children)} outlets)"
                )
            child = children[idx]
            if not isinstance(child, dict) or not child.get("id"):
                raise RuntimeError(f"{where} returned an outlet without an id")
            request["context"] = {"child_ids": [child["id"]]}
            state = child.get("state")
            outlet_on = None if state is None else bool(state)
        else:
            if self.plug_index > 1:
                raise RuntimeError(
                    f"Outlet index {self.plug_index} given, but the Kasa device "
                    f"at {self.address} reports no outlets"
                )
            relay = sysinfo.get("relay_state")
            outlet_on = None if relay is None else bool(relay)

        response = await device.protocol.query(request)
        emeter = response.get("emeter") if isinstance(response, dict) else None
        if not isinstance(emeter, dict):
            raise RuntimeError(f"{where} returned no meter response")
        # The device may refuse the whole module or just the method. IOT
        # err_code -1 is "module not support": no meter after all.
        if emeter.get("err_code") == -1:
            raise MeteringNotSupportedError(
                f"The Kasa device at {self.address} ({model}) refused its "
                "energy meter module "
                f"({emeter.get('err_msg') or 'err_code -1'}), so this outlet "
                "can't be metered"
            )
        _raise_if_refused(where, emeter)
        realtime = emeter.get("get_realtime")
        if not isinstance(realtime, dict):
            raise RuntimeError(f"{where} returned no realtime reading")
        if realtime.get("err_code") == -2:  # "member not support"
            raise MeteringNotSupportedError(
                f"The Kasa device at {self.address} ({model}) refused its "
                "realtime meter reading "
                f"({realtime.get('err_msg') or 'err_code -2'}), so this "
                "outlet can't be metered"
            )
        _raise_if_refused(where, realtime)
        status = EmeterStatus(realtime)
        try:
            watts = None if status.power is None else round(float(status.power), 3)
            volts = _rounded(status.voltage)
            amps = _rounded(status.current)
        except (TypeError, ValueError) as e:
            raise RuntimeError(f"{where} returned a malformed reading: {e}") from e
        if watts is None:
            raise RuntimeError(f"{where} returned no power reading")
        return PowerReading(
            watts=watts,
            volts=volts,
            amps=amps,
            measured_at=timeutil.now(),
            outlet_on=outlet_on,
        )

    def _reading_from_module(self, device, target) -> PowerReading:
        """read_power for a device python-kasa has updated (SMART devices):
        its Energy module."""
        from kasa import Module

        energy = target.modules.get(Module.Energy)
        if energy is None:
            raise MeteringNotSupportedError(
                f"The Kasa device at {self.address} ({device.model}) "
                "has no energy meter, so this outlet can't be metered"
            )
        watts = energy.current_consumption
        if watts is None:
            raise RuntimeError(
                f"The Kasa device at {self.address} [{self.plug_index}] "
                "returned no power reading"
            )
        return PowerReading(
            watts=round(float(watts), 3),
            volts=_rounded(energy.voltage),
            amps=_rounded(energy.current),
            measured_at=timeutil.now(),
            outlet_on=bool(target.is_on),
        )


async def query_iot_sysinfo(device) -> dict | None:
    """Query an IOT device's sysinfo (its outlets with their full ids, its
    features); None when the answer has none. The power poller queries it
    every few seconds and passes it to ``_read_iot_meter``, so each
    reading costs one query."""
    from kasa.device_factory import GET_SYSINFO_QUERY

    return _sysinfo_of(await device.protocol.query(GET_SYSINFO_QUERY))


def _sysinfo_of(info) -> dict | None:
    """The sysinfo dict in a ``get_sysinfo`` response
    (``{"system": {"get_sysinfo": {...}}}``), or None when it has none."""
    if not isinstance(info, dict):
        return None
    system = info.get("system")
    sysinfo = system.get("get_sysinfo") if isinstance(system, dict) else None
    return sysinfo if isinstance(sysinfo, dict) and sysinfo else None


async def _disconnect_quietly(device) -> None:
    """Disconnect, for KASA_DISCONNECT_SECONDS at most, logging rather than
    raising a failure, so it never replaces the result or error of the
    call that ends with it, or holds up its cancellation."""
    try:
        await asyncio.wait_for(device.disconnect(), KASA_DISCONNECT_SECONDS)
    except Exception as e:  # noqa: BLE001 - the call's own result matters
        logger.debug("Kasa disconnect failed: %s: %s", type(e).__name__, e)


async def _end_attempt(device) -> None:
    """Disconnect as an attempt's last step. If the attempt is cancelled
    (its time is up, say) meanwhile, only the disconnecting stops: the
    device has answered, and that result or error stands. Not for a
    long-lived task, which must see its cancellation."""
    try:
        await _disconnect_quietly(device)
    except asyncio.CancelledError:
        logger.debug("Kasa disconnect cut short")


def _preload_kasa() -> None:
    """Import python-kasa before a call's time starts to count: a fresh
    process on a loaded host may need seconds, and an import can't be
    cancelled. A failure is left to the attempt, which reports it."""
    try:
        importlib.import_module("kasa")
        importlib.import_module("kasa.device_factory")
        importlib.import_module("kasa.iot")
    except Exception as e:  # noqa: BLE001 - raised again by the attempt
        logger.debug("Importing python-kasa failed: %s", e)


def _raise_if_refused(where: str, part: dict) -> None:
    """Raise RuntimeError (not retried) with the device's own message when
    a response part carries a nonzero ``err_code``."""
    if part.get("err_code", 0) != 0:
        reason = part.get("err_msg") or f"err_code {part.get('err_code')}"
        raise RuntimeError(f"{where} refused the meter read: {reason}")


def _send_once(target) -> None:
    """Keep python-kasa from repeating the next query on ``target`` itself:
    by default its protocols send a request up to 4 times when the answer
    times out or is lost, a switch command included."""
    protocol = getattr(target, "protocol", None)
    if protocol is not None:
        protocol.query = partial(protocol.query, retry_count=0)


def _is_timeout(error: BaseException | None) -> bool:
    """Whether ``error`` is a timeout, or was caused by one: python-kasa
    wraps those of an IOT device's queries in a plain KasaException."""
    while error is not None:
        # asyncio's is a class of its own on Python 3.10.
        if isinstance(error, (TimeoutError, asyncio.TimeoutError)):
            return True
        error = error.__cause__
    return False


def _error_name(error: Exception) -> str:
    """The error's type, as messages show it."""
    if isinstance(error, AttemptTimeout):
        return "TimeoutError"
    return type(error).__name__


def _rounded(value) -> float | None:
    """A meter value to 3 decimals (mV, mA), or None when not reported."""
    return None if value is None else round(float(value), 3)
