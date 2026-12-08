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
"""

import asyncio
import importlib
import logging
import sys
import threading
import time
import zoneinfo
from datetime import timezone
from functools import lru_cache, wraps

from labctl.core import timeutil
from labctl.core.config import load_config
from labctl.extras import DIST_NAME, BrokenExtraError, MissingExtraError, is_missing
from labctl.power.base import (
    MeteringNotSupportedError,
    PowerController,
    PowerMeter,
    PowerReading,
    PowerState,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Per-host state cache
# ---------------------------------------------------------------------------

# Default TTL for cached states. Tuned to span a single monitor
# `check_all` parallel batch (typically completes in <1 s) without
# letting external state changes go unnoticed for long. CLI/MCP fresh
# processes start with empty caches, so this only matters within the
# daemon and within long-running web requests.
KASA_STATE_TTL_SECONDS = 5.0

_kasa_state_cache: dict[str, tuple[float, dict[int, bool]]] = {}
_kasa_host_locks: dict[str, threading.Lock] = {}
_kasa_cache_meta_lock = threading.Lock()


def _get_host_lock(host: str) -> threading.Lock:
    """Return (lazily creating) the per-host serialization lock."""
    with _kasa_cache_meta_lock:
        lock = _kasa_host_locks.get(host)
        if lock is None:
            lock = threading.Lock()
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


def _invalidate_host(host: str) -> None:
    """Drop the cache entry for a host so the next read refreshes."""
    with _kasa_cache_meta_lock:
        _kasa_state_cache.pop(host, None)


def _clear_kasa_caches() -> None:
    """Reset all per-host caches. Test-only entry point."""
    with _kasa_cache_meta_lock:
        _kasa_state_cache.clear()
        _kasa_host_locks.clear()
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
            await device.disconnect()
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
                await device.disconnect()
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
            await device.disconnect()
            raise RuntimeError(
                f"Outlet index {self.plug_index} given, but the Kasa device "
                f"at {self.address} reports no outlets"
            )
        return device, device

    def _run_async(self, coro_factory, action: str, retries: int = 2):
        """
        Execute an async coro factory with retry/logging.

        The *factory* pattern (rather than passing the coro directly)
        ensures each retry attempt creates a fresh awaitable — async
        coros are single-shot.

        Retries on authentication / transient errors (e.g. a strip
        refusing a burst of concurrent handshakes). An authentication
        error that persists with python-kasa < 0.12 is usually the
        device needing KLAP v2, which no retry fixes; the final error
        says so (see _klap_v2_hint).

        Logging policy:
          - Retry attempts log at WARNING so they show in default
            (INFO) logs without enabling debug.
          - A successful retry logs at INFO so the recovery is visible.
          - Final failure logs at ERROR (in addition to raising), so
            the full attempt history is captured even when the caller
            only surfaces the exception text.
        """
        last_error = None
        total_attempts = 1 + retries
        for attempt in range(total_attempts):
            try:
                # If already inside an async event loop (e.g., MCP server),
                # run in a new thread to avoid "cannot call asyncio.run()
                # from a running event loop" error.
                try:
                    asyncio.get_running_loop()
                    in_loop = True
                except RuntimeError:
                    in_loop = False
                if in_loop:
                    import concurrent.futures

                    with concurrent.futures.ThreadPoolExecutor() as pool:
                        future = pool.submit(asyncio.run, coro_factory())
                        result = future.result(timeout=self.timeout + 10)
                else:
                    result = asyncio.run(coro_factory())

                if attempt > 0:
                    logger.info(
                        "Kasa %s for %s[%d] succeeded on attempt %d/%d",
                        action,
                        self.address,
                        self.plug_index,
                        attempt + 1,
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
            except RuntimeError:
                raise
            except Exception as e:
                last_error = e
                if attempt < retries:
                    logger.warning(
                        "Kasa %s attempt %d/%d failed for %s[%d]: "
                        "%s: %s — retrying in 2s",
                        action,
                        attempt + 1,
                        total_attempts,
                        self.address,
                        self.plug_index,
                        type(e).__name__,
                        e,
                    )
                    time.sleep(2)
                    continue
                break

        error_type = type(last_error).__name__
        msg = (
            f"Kasa {action} failed for {self.address} "
            f"[{self.plug_index}] after {total_attempts} attempts: "
            f"{error_type}: {last_error}"
        )
        if error_type == "AuthenticationError" and self._load_credentials():
            msg += _klap_v2_hint()
        logger.error(msg)
        raise RuntimeError(msg) from last_error

    def _run(self, coro_func, action: str, retries: int = 2):
        """Per-outlet flow used by writes — discovers, runs, disconnects."""

        def factory():
            async def go():
                device, target = await self._get_device()
                try:
                    return await coro_func(device, target)
                finally:
                    await device.disconnect()

            return go()

        return self._run_async(factory, action, retries)

    def _fetch_all_outlet_states(self) -> dict[int, bool]:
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
                    await device.disconnect()

            return go()

        return self._run_async(factory, "get_state", retries=2)

    def power_on(self) -> bool:
        """Turn power on."""
        logger.debug("Kasa power_on: %s[%d]", self.address, self.plug_index)

        async def _on(device, target):
            await target.turn_on()
            logger.debug("Power ON sent to %s[%d]", self.address, self.plug_index)
            return True

        # Serialize with concurrent reads on the same host and invalidate
        # so the next get_state() reflects the change.
        with _get_host_lock(self.address):
            try:
                return self._run(_on, "power_on")
            finally:
                _invalidate_host(self.address)

    def power_off(self) -> bool:
        """Turn power off."""
        logger.debug("Kasa power_off: %s[%d]", self.address, self.plug_index)

        async def _off(device, target):
            await target.turn_off()
            logger.debug("Power OFF sent to %s[%d]", self.address, self.plug_index)
            return True

        with _get_host_lock(self.address):
            try:
                return self._run(_off, "power_off")
            finally:
                _invalidate_host(self.address)

    def get_state(self) -> PowerState:
        """Get current power state, using the per-host cache when fresh.

        Concurrent callers on the same host serialize through a per-host
        lock so the strip sees one KLAP handshake per cache window
        instead of one per outlet. This eliminates the parallel-handshake
        contention that the strip rate-limits as auth failures.
        """
        logger.debug("Kasa get_state: %s[%d]", self.address, self.plug_index)

        cached = _read_cached_state(self.address, self.plug_index)
        if cached is not None:
            return PowerState.ON if cached else PowerState.OFF

        with _get_host_lock(self.address):
            # Double-check after acquiring the lock — another caller may
            # have just populated the cache while we were waiting.
            cached = _read_cached_state(self.address, self.plug_index)
            if cached is not None:
                return PowerState.ON if cached else PowerState.OFF

            states = self._fetch_all_outlet_states()
            _store_host_state(self.address, states)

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
                        await _disconnect_quietly(device)
                root, target = await self._get_device(device)
                try:
                    return self._reading_from_module(root, target)
                finally:
                    await _disconnect_quietly(root)

            return go()

        # Serialized with switching and state reads on the same host in
        # this process, so a read never adds a concurrent handshake there.
        # (The lock is per process: another labctl process can still switch
        # the strip meanwhile, as two processes' switches can.)
        with _get_host_lock(self.address):
            # One retry, not two: a read holds this lock while it retries,
            # and a reading is cheap to ask for again.
            return self._run_async(factory, "read_power", retries=1)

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
    """Disconnect, logging rather than raising a failure, so it never
    replaces the error that ended the read."""
    try:
        await device.disconnect()
    except Exception as e:  # noqa: BLE001 - the read's own result matters
        logger.debug("Kasa disconnect failed: %s: %s", type(e).__name__, e)


def _raise_if_refused(where: str, part: dict) -> None:
    """Raise RuntimeError (not retried) with the device's own message when
    a response part carries a nonzero ``err_code``."""
    if part.get("err_code", 0) != 0:
        reason = part.get("err_msg") or f"err_code {part.get('err_code')}"
        raise RuntimeError(f"{where} refused the meter read: {reason}")


def _rounded(value) -> float | None:
    """A meter value to 3 decimals (mV, mA), or None when not reported."""
    return None if value is None else round(float(value), 3)
