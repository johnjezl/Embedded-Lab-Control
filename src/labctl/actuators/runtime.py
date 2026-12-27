"""Runtime layer between the manager's persistent state and drivers.

Implements the user-facing verbs (`actuate`, `release`, `press`, etc.)
in terms of :class:`labctl.actuators.base.RelayDriver` calls, with:

  * Per-channel non-blocking locks so concurrent verbs on the same
    channel surface a clean "channel busy" error rather than racing.
  * Verb/shape congruence enforcement (`actuate`/`release` need a
    latch binding; `press` needs a momentary binding) — see
    docs/SPEC_actuators.md §"Verb / shape congruence".
  * Atomic state updates: a successful write stamps `last_state`,
    bumps `cycle_count`, and updates `desired_state` in that order.
    Failed writes leave persistent state untouched, so a daemon
    restart's safe-drive logic (Phase 5) sees the truth.

Used by the CLI (`labctl actuate / release / press / bindings status`)
and, in Phase 7, the MCP server.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Callable, Optional

from labctl.actuators import get_driver
from labctl.actuators.base import (
    DriverError,
    ProbeOutcome,
    ProbeResult,
    RelayDriver,
    Transport,
    WriteOutcome,
)
from labctl.core import timeutil
from labctl.core.models import (
    POST_POWER_INACTIVE,
    Actuator,
    ActuatorChannel,
    Binding,
    ChannelState,
    DesiredState,
    SamplePhase,
    ShapeMode,
)
from labctl.power.base import (
    PowerOffFailedError,
    PowerOutcomeUnknownError,
    cycle_step,
)

if TYPE_CHECKING:
    from labctl.core.manager import ResourceManager
    from labctl.core.models import SBC

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class ActuationError(Exception):
    """Driver-level failure during a verb (e.g. WRITE_FAILED, DEVICE_GONE)."""


class OutletBusyError(ActuationError):
    """Another power cycle of the board's outlet is running, in this
    process or another (#38, D036). Nothing was switched."""

    def __init__(self, board: str) -> None:
        super().__init__(
            f"a power cycle of {board!r}'s power outlet is already in progress; "
            "nothing was switched"
        )


class ClaimLostDuringWait(ActuationError):
    """A power-on's ``after_wait`` check found the caller may no longer
    change the board: its claim lapsed or someone else claimed it while the
    power-on waited out the outlet's cycle delay (#143). Nothing was
    switched. ``refusal`` is the surface's own refusal (a claim, or a
    ready answer), for it to report as it reports any claim refusal."""

    def __init__(self, board: str, refusal=None):
        super().__init__(
            f"{board!r} was claimed by someone else (or the claim lapsed) while "
            "this power-on waited out its cycle delay; nothing was switched"
        )
        self.refusal = refusal


class PowerLeftOffError(ActuationError):
    """The caller lost the board while an operation had it switched off
    (its claim lapsed or was released, or someone else claimed the board
    or one sharing its hardware), so it was left off and nothing more was
    switched: powering it on would act under someone else's claim (#143,
    D033). ``board`` is the board, ``boards`` every board left off (it
    first, then those sharing its outlet), ``reason`` why. ``state`` is
    ``off``, unless labctl has switched the outlet on since (the new holder,
    say): then it is ``on`` and ``boards`` is empty. ``off_at`` is when the
    operation switched it off, if known. Build it with
    :func:`left_off_error`."""

    def __init__(
        self,
        what: str,
        names: list[str],
        reason: str,
        state: str = "off",
        off_at: Optional[datetime] = None,
    ):
        self.board = names[0]
        self.boards = list(names) if state == "off" else []
        self.reason = str(reason)
        self.state = state
        self.off_at = off_at
        if state == "off":
            left = f"{_names_left_off(names)} (nothing more was switched)"
        else:
            left = (
                f"nothing more was switched, and {self.board!r} has been "
                "switched on by someone else since"
            )
        super().__init__(f"{what} stopped after the power-off: {self.reason}; {left}")


class PrePowerCheckError(ActuationError):
    """A pre_power actuator can't be used; power was not switched."""


class BindingShapeError(Exception):
    """Verb does not match the binding's declared shape."""


class ChannelBusyError(Exception):
    """Per-channel lock could not be acquired (another verb is in flight)."""


# ---------------------------------------------------------------------------
# Per-channel locks (process-local)
# ---------------------------------------------------------------------------


_channel_locks: dict[int, threading.Lock] = {}
_channel_locks_meta = threading.Lock()


def _get_channel_lock(channel_id: int) -> threading.Lock:
    with _channel_locks_meta:
        lock = _channel_locks.get(channel_id)
        if lock is None:
            lock = threading.Lock()
            _channel_locks[channel_id] = lock
        return lock


def _clear_runtime_state() -> None:
    """Test-only: drop all per-channel locks."""
    with _channel_locks_meta:
        _channel_locks.clear()


def drop_channel_lock(channel_id: int) -> None:
    """Drop the per-channel lock entry, if any.

    Called when a channel (or its parent actuator) is deleted so the
    process-local lock dict doesn't accumulate stale entries across
    reprovisioning. Safe to call for IDs that never had a lock.
    """
    with _channel_locks_meta:
        _channel_locks.pop(channel_id, None)


@contextmanager
def _channel_lock(channel_id: int):
    """Non-blocking acquire; raise :class:`ChannelBusyError` if held."""
    lock = _get_channel_lock(channel_id)
    if not lock.acquire(blocking=False):
        raise ChannelBusyError(
            f"channel {channel_id} is busy (another operation in flight)"
        )
    try:
        yield
    finally:
        lock.release()


def check_no_channel_busy_for_sbc(manager, sbc_id: int) -> None:
    """Snapshot check: raise :class:`ChannelBusyError` if any binding's
    channel is currently held by an in-flight verb.

    Called from ``claim_sbc`` so a claim can't sneak in while another
    process is mid-actuate. Locks are released immediately after the
    check — claim ownership across processes is enforced by the DB-
    backed claim, not by these in-memory locks.
    """
    bindings = manager.list_bindings(sbc_id=sbc_id)
    acquired: list[threading.Lock] = []
    busy: Optional[Binding] = None
    try:
        for b in bindings:
            lock = _get_channel_lock(b.actuator_channel_id)
            if lock.acquire(blocking=False):
                acquired.append(lock)
            else:
                busy = b
                break
    finally:
        for lock in acquired:
            lock.release()
    if busy is not None:
        label = (
            f"{busy.actuator_name}[{busy.channel_index}]"
            if busy.actuator_name
            else f"channel id {busy.actuator_channel_id}"
        )
        raise ChannelBusyError(
            f"actuator channel {label} is busy " f"(binding {busy.purpose!r} in flight)"
        )


# ---------------------------------------------------------------------------
# Driver helpers
# ---------------------------------------------------------------------------


def _build_transport(actuator: Actuator) -> Transport:
    return Transport(
        device_path=actuator.device_path,
        vid=actuator.vid,
        pid=actuator.pid,
        serial_no=actuator.serial_no,
    )


def _close_driver(driver: RelayDriver, actuator: Actuator) -> None:
    """Close ``driver``; an error doing so is logged, not raised (#101).

    Closing comes after the write: what the write returned (or raised) is
    what happened to the relay, and a failed close doesn't change it. So
    the verbs record and report the write's result alone. An interrupt
    (Ctrl+C while closing) is not an Exception and still propagates.
    """
    try:
        driver.close()
    except Exception as e:  # noqa: BLE001
        logger.warning(
            "closing the driver of actuator %r failed: %s",
            actuator.name,
            str(e) or type(e).__name__,
        )


@contextmanager
def open_driver_for(actuator: Actuator) -> RelayDriver:
    """Open a driver for ``actuator`` and close it on exit (an error
    closing it is only logged: :func:`_close_driver`).

    A driver that isn't implemented or can't open its device raises
    :class:`ActuationError`, which the verbs' callers report, rather than
    a bare DriverError or NotImplementedError.
    """
    try:
        driver = get_driver(
            actuator.driver, expected_channel_count=len(actuator.channels) or None
        )
        driver.open(_build_transport(actuator))
    except (DriverError, NotImplementedError) as e:
        raise ActuationError(str(e)) from e
    try:
        yield driver
    finally:
        _close_driver(driver, actuator)


def _opposite(state: ChannelState) -> ChannelState:
    return ChannelState.OPEN if state is ChannelState.CLOSED else ChannelState.CLOSED


def _drive(
    driver: RelayDriver, channel_index: int, target: ChannelState
) -> WriteOutcome:
    return driver.set_channel(channel_index, closed=target is ChannelState.CLOSED)


#: The binding verbs recorded on the other boards bound to the channel,
#: and the action they are recorded as there (on the board itself:
#: ``release`` on an SBC is a claim release).
_ECHOED_VERBS = {
    "actuate": "actuate",
    "press": "press",
    "release": "release_binding",
    # A strap a power action drives: on a board sharing the channel it is
    # a relay change like any other (custody counts it there).
    "pre_power_apply": "pre_power_apply",
}


def _relay_sharers(
    manager: "ResourceManager",
    channel: ActuatorChannel,
    origin: Optional[str] = None,
) -> list[SBC]:
    """The boards (other than the one named ``origin``) bound to
    ``channel`` or to the same channel of another record for its relay
    board."""
    bindings = manager.list_bindings(
        channel_ids=manager.channels_on_same_device({channel.id})
    )
    names = sorted({b.sbc_name for b in bindings if b.sbc_name not in (None, origin)})
    boards = (manager.get_sbc_by_name(n) for n in names)
    return [b for b in boards if b is not None]


def _audit_actuator_event(
    manager,
    action: str,
    binding: Binding,
    actuator: Actuator,
    channel: ActuatorChannel,
    target: ChannelState,
    *,
    ok: bool,
    error: Optional[str] = None,
    extra: Optional[dict] = None,
    interrupted: bool = False,
) -> None:
    """Emit an audit_log row for a binding-mediated hardware write.

    Hardware writes are operationally significant and the activity
    stream is the project's "who did what to which device" log. Every
    successful or failed actuate/release/press lands here.

    It is called once the channel was driven (or a drive was attempted),
    so an actuate/release/press is also recorded on each other board
    bound to that relay channel, as ``actuate``/``release_binding``/
    ``press`` with ``via=<this board>`` (#57).

    Defensive: any failure here is logged but never raised — a verb
    that physically succeeded must not be reported as failed because
    audit bookkeeping went sideways.
    """
    try:
        from labctl.core import audit

        details: dict = {
            "actuator": actuator.name,
            "channel": channel.channel_index,
            "target_state": target.value,
        }
        if extra:
            details.update(extra)
        if error is not None:
            details["error"] = error
        result = "interrupted" if interrupted else "ok" if ok else "error"
        audit.emit(
            manager.db,
            action=action,
            entity_type="binding",
            entity_id=binding.id,
            entity_name=(
                f"{binding.sbc_name}:{binding.purpose}"
                if binding.sbc_name
                else binding.purpose
            ),
            result=result,
            details=details,
        )
        if action in _ECHOED_VERBS and binding.sbc_name:
            audit.record_on_sharers(
                manager.db,
                _relay_sharers(manager, channel, binding.sbc_name),
                _ECHOED_VERBS[action],
                result,
                via=binding.sbc_name,
                via_id=binding.sbc_id,
                details=details,
            )
    except Exception as e:  # noqa: BLE001
        logger.warning(
            "audit emit failed for action=%s binding=%s: %s",
            action,
            binding.purpose,
            e,
        )


def _raised(exc: BaseException) -> dict:
    """``_audit_actuator_event`` arguments for a drive that raised instead
    of returning a WriteOutcome (a serial error, Ctrl+C part way): the
    channel may have changed, so it is recorded, ``error`` or
    ``interrupted``, as audit.Target records an action that raised. The
    caller re-raises."""
    interrupted = not isinstance(exc, Exception)
    return {
        "ok": False,
        "error": (
            type(exc).__name__ if interrupted else (str(exc) or type(exc).__name__)
        ),
        "interrupted": interrupted,
    }


def _audit_raw_actuator_set(
    manager,
    actuator: Actuator,
    channel: ActuatorChannel,
    target: ChannelState,
    *,
    ok: bool,
    error: Optional[str] = None,
    interrupted: bool = False,
) -> None:
    """Audit-log a raw `actuator set` that bypasses any binding. It is
    also recorded on each board bound to that relay channel, with
    ``via=<actuator>[<channel>]`` and ``channel_id`` (#57)."""
    try:
        from labctl.core import audit

        details: dict = {
            "channel": channel.channel_index,
            "target_state": target.value,
            "raw": True,
        }
        if error is not None:
            details["error"] = error
        name = f"{actuator.name}[{channel.channel_index}]"
        result = "interrupted" if interrupted else "ok" if ok else "error"
        audit.emit(
            manager.db,
            action="actuator_set",
            entity_type="actuator_channel",
            entity_id=channel.id,
            entity_name=name,
            result=result,
            details=details,
        )
        audit.record_on_sharers(
            manager.db,
            _relay_sharers(manager, channel),
            "actuator_set",
            result,
            via=name,
            details=details,
            channel_id=channel.id,
        )
    except Exception as e:  # noqa: BLE001
        logger.warning(
            "audit emit failed for actuator_set %s[%d]: %s",
            actuator.name,
            channel.channel_index,
            e,
        )


def drive_raw(
    manager,
    driver: RelayDriver,
    transport,
    actuator: Actuator,
    channel: ActuatorChannel,
    target: ChannelState,
) -> WriteOutcome:
    """Open ``driver`` on ``transport``, drive ``channel`` to ``target``,
    and close it: the raw `actuator set` write, for the CLI and MCP. A
    write that raises once the driver is open (a serial error, Ctrl+C) may
    have moved the relay, so it is recorded, ``error`` or ``interrupted``,
    as the binding verbs record theirs, and re-raised; a driver that
    didn't open records nothing. The caller records the returned outcome
    (and stamps the channel's state if it is OK). An error closing the
    driver is only logged (:func:`_close_driver`); Ctrl+C while closing
    propagates, so the outcome is recorded here: the caller never sees it.
    """
    opened = False
    try:
        driver.open(transport)
        opened = True
        outcome = _drive(driver, channel.channel_index, target)
    except BaseException as exc:
        if opened:
            _audit_raw_actuator_set(manager, actuator, channel, target, **_raised(exc))
        _close_driver(driver, actuator)
        raise
    try:
        _close_driver(driver, actuator)
    except BaseException:
        ok = outcome is WriteOutcome.OK
        if ok:
            manager.update_channel_state(channel.id, target)
        _audit_raw_actuator_set(
            manager,
            actuator,
            channel,
            target,
            ok=ok,
            error=None if ok else outcome.value,
        )
        raise
    return outcome


def _audit_safe_drive(
    manager, summary: dict, *, ok: bool, error: Optional[str] = None
) -> None:
    """Emit a synthetic 'safe_drive' audit event summarizing daemon-start
    reconciliation: which channels were left held, which were driven to
    default, and which writes failed. This is the activity-stream
    counterpart to the per-channel logger.warning lines."""
    try:
        from labctl.core import audit

        details: dict = {
            "held_count": len(summary.get("held", [])),
            "drove_count": len(summary.get("drove", [])),
            "failed_count": len(summary.get("failed", [])),
            "held": summary.get("held", []),
            "drove": summary.get("drove", []),
            "failed": summary.get("failed", []),
        }
        if error is not None:
            details["error"] = error
        audit.emit(
            manager.db,
            action="safe_drive",
            entity_type="daemon",
            entity_name="actuators",
            result="ok" if ok else "error",
            details=details,
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("audit emit failed for safe_drive: %s", e)


def _audit_pre_power_apply(
    manager,
    binding: Binding,
    actuator: Actuator,
    channel: ActuatorChannel,
    target: ChannelState,
    *,
    ok: bool,
    error: Optional[str] = None,
    cycle_changed: Optional[bool] = None,
) -> None:
    """Emit a 'pre_power_apply' audit event for a strap driven before a
    power transition. Distinct from 'actuate' so the activity stream
    distinguishes operator-initiated verbs from automatic power-flow
    re-application.

    ``cycle_changed`` indicates whether the channel was already in the
    target state pre-write (False) or required a real transition (True).
    Lets operators read paired actuate→pre_power events without thinking
    the strap was double-toggled.
    """
    extra: dict = {"desired_state": binding.desired_state.value}
    if cycle_changed is not None:
        extra["cycle_changed"] = cycle_changed
    _audit_actuator_event(
        manager,
        "pre_power_apply",
        binding,
        actuator,
        channel,
        target,
        ok=ok,
        error=error,
        extra=extra,
    )


# ---------------------------------------------------------------------------
# Verb implementations
# ---------------------------------------------------------------------------


def _resolve(manager, binding: Binding) -> tuple[Actuator, ActuatorChannel]:
    """Load the actuator + channel referenced by a binding.

    Returns the channel record (so the caller can stamp last_state).
    """
    channel_row = manager.db.execute_one(
        "SELECT * FROM actuator_channels WHERE id = ?",
        (binding.actuator_channel_id,),
    )
    if not channel_row:
        raise ActuationError(
            f"binding {binding.id} references missing channel "
            f"{binding.actuator_channel_id}"
        )
    channel = ActuatorChannel.from_row(channel_row)
    actuator = manager.get_actuator(channel.actuator_id)
    if actuator is None:
        raise ActuationError(
            f"binding {binding.id} references missing actuator "
            f"{channel.actuator_id}"
        )
    return actuator, channel


def _require_shape(binding: Binding, expected: ShapeMode, verb: str) -> None:
    if binding.shape_mode is not expected:
        if expected is ShapeMode.LATCH:
            hint = (
                "Use 'press' for momentary bindings, or rebind with "
                "--mode latch for sustained state."
            )
        else:
            hint = (
                "Use 'actuate'/'release' for latch bindings, or rebind "
                "with --mode momentary if you want press semantics."
            )
        raise BindingShapeError(
            f"{verb!r} requires a {expected.value} binding; "
            f"{binding.purpose!r} is bound as {binding.shape_mode.value}. {hint}"
        )


def actuate_binding(manager, binding: Binding) -> None:
    """Drive a latch binding to its active state and persist intent."""
    _require_shape(binding, ShapeMode.LATCH, "actuate")
    actuator, channel = _resolve(manager, binding)
    target = binding.shape_active

    with _channel_lock(channel.id):
        driving = False
        try:
            with open_driver_for(actuator) as driver:
                driving = True
                outcome = _drive(driver, channel.channel_index, target)
                driving = False  # returned: recorded here, before the close
                if outcome is not WriteOutcome.OK:
                    _audit_actuator_event(
                        manager,
                        "actuate",
                        binding,
                        actuator,
                        channel,
                        target,
                        ok=False,
                        error=outcome.value,
                    )
                    raise ActuationError(
                        f"actuate failed: driver returned {outcome.value}"
                    )
                # Atomic: channel state + binding desired_state in one
                # transaction.
                manager.commit_actuation(
                    channel.id, target, binding.id, DesiredState.ASSERTED
                )
                _audit_actuator_event(
                    manager,
                    "actuate",
                    binding,
                    actuator,
                    channel,
                    target,
                    ok=True,
                )
        except BaseException as exc:
            if driving:  # the write raised (not the open or the close)
                _audit_actuator_event(
                    manager,
                    "actuate",
                    binding,
                    actuator,
                    channel,
                    target,
                    **_raised(exc),
                )
            raise


def release_binding(manager, binding: Binding) -> None:
    """Drive a latch binding away from its active state."""
    _require_shape(binding, ShapeMode.LATCH, "release")
    actuator, channel = _resolve(manager, binding)
    target = _opposite(binding.shape_active)

    with _channel_lock(channel.id):
        driving = False
        try:
            with open_driver_for(actuator) as driver:
                driving = True
                outcome = _drive(driver, channel.channel_index, target)
                driving = False  # returned: recorded here, before the close
                if outcome is not WriteOutcome.OK:
                    _audit_actuator_event(
                        manager,
                        "release",
                        binding,
                        actuator,
                        channel,
                        target,
                        ok=False,
                        error=outcome.value,
                    )
                    raise ActuationError(
                        f"release failed: driver returned {outcome.value}"
                    )
                manager.commit_actuation(
                    channel.id, target, binding.id, DesiredState.RELEASED
                )
                _audit_actuator_event(
                    manager,
                    "release",
                    binding,
                    actuator,
                    channel,
                    target,
                    ok=True,
                )
        except BaseException as exc:
            if driving:  # the write raised (not the open or the close)
                _audit_actuator_event(
                    manager,
                    "release",
                    binding,
                    actuator,
                    channel,
                    target,
                    **_raised(exc),
                )
            raise


def press_binding(manager, binding: Binding, *, sleep_fn=None) -> None:
    """Pulse a momentary binding to active for momentary_pulse_ms then back.

    Both writes must succeed. If the second write fails the channel may
    be left asserted — we surface that as :class:`ActuationError` so
    the operator can intervene; ``last_state`` reflects the last
    successful drive.
    """
    _require_shape(binding, ShapeMode.MOMENTARY, "press")
    if not binding.momentary_pulse_ms or binding.momentary_pulse_ms <= 0:
        raise ActuationError(f"binding {binding.purpose!r} has no momentary_pulse_ms")

    actuator, channel = _resolve(manager, binding)
    active = binding.shape_active
    inactive = _opposite(active)

    with _channel_lock(channel.id):
        driving = asserted = False
        try:
            with open_driver_for(actuator) as driver:
                driving = True
                out1 = _drive(driver, channel.channel_index, active)
                if out1 is not WriteOutcome.OK:
                    driving = False  # recorded here
                    _audit_actuator_event(
                        manager,
                        "press",
                        binding,
                        actuator,
                        channel,
                        active,
                        ok=False,
                        error=f"assert: {out1.value}",
                        extra={"pulse_ms": binding.momentary_pulse_ms},
                    )
                    raise ActuationError(f"press: failed to assert: {out1.value}")
                asserted = True  # before the state write, which can fail
                manager.update_channel_state(channel.id, active)

                (sleep_fn or time.sleep)(binding.momentary_pulse_ms / 1000.0)

                out2 = _drive(driver, channel.channel_index, inactive)
                driving = False  # returned: recorded here, before the close
                if out2 is not WriteOutcome.OK:
                    _audit_actuator_event(
                        manager,
                        "press",
                        binding,
                        actuator,
                        channel,
                        inactive,
                        ok=False,
                        error=f"release: {out2.value}",
                        extra={
                            "pulse_ms": binding.momentary_pulse_ms,
                            "left_in_state": active.value,
                        },
                    )
                    raise ActuationError(
                        f"press: assert ok, but release failed ({out2.value}). "
                        f"Channel may be left in {active.value} state."
                    )
                manager.update_channel_state(channel.id, inactive)
                _audit_actuator_event(
                    manager,
                    "press",
                    binding,
                    actuator,
                    channel,
                    inactive,
                    ok=True,
                    extra={"pulse_ms": binding.momentary_pulse_ms},
                )
        except BaseException as exc:
            if driving:
                extra: dict = {"pulse_ms": binding.momentary_pulse_ms}
                if asserted:  # raised after the assert: may be left there
                    extra["left_in_state"] = active.value
                _audit_actuator_event(
                    manager,
                    "press",
                    binding,
                    actuator,
                    channel,
                    active,
                    extra=extra,
                    **_raised(exc),
                )
            raise


# ---------------------------------------------------------------------------
# Status / inspection
# ---------------------------------------------------------------------------


def binding_status(manager, binding: Binding) -> dict:
    """Return a dict describing the current binding state for display.

    Does not touch the hardware — pure DB read. Combine with
    :func:`probe_actuator` if you also want a fresh reachability check.
    """
    actuator, channel = _resolve(manager, binding)
    return {
        "binding": {
            "sbc": binding.sbc_name,
            "purpose": binding.purpose,
            "shape_mode": binding.shape_mode.value,
            "shape_active": binding.shape_active.value,
            "sample_phase": binding.sample_phase.value,
            **(
                {"sample_phase_note": POST_POWER_INACTIVE}
                if binding.sample_phase is SamplePhase.POST_POWER
                else {}
            ),
            "momentary_pulse_ms": binding.momentary_pulse_ms,
            "desired_state": binding.desired_state.value,
        },
        "actuator": {
            "name": actuator.name,
            "driver": actuator.driver.value,
            "device_path": actuator.device_path,
        },
        "channel": {
            "index": channel.channel_index,
            "default_state": channel.default_state.value,
            "last_state": (channel.last_state.value if channel.last_state else None),
            "last_changed_at": timeutil.iso(channel.last_changed_at),
            "cycle_count": channel.cycle_count,
        },
    }


def probe_actuator(actuator: Actuator) -> ProbeOutcome:
    """Probe an actuator and return the outcome (read-only)."""
    try:
        with open_driver_for(actuator) as driver:
            return driver.probe()
    except Exception as e:  # noqa: BLE001
        return ProbeOutcome(result=ProbeResult.UNREACHABLE, detail=str(e))


# ---------------------------------------------------------------------------
# Power-aware integration (Phase 5)
# ---------------------------------------------------------------------------


def _bindings_with_sample_phase(manager, sbc_id: int, phase) -> list[Binding]:
    """Return bindings on ``sbc_id`` whose sample_phase matches ``phase``."""
    return [b for b in manager.list_bindings(sbc_id=sbc_id) if b.sample_phase == phase]


def check_pre_power_actuators(manager, sbc) -> None:
    """Raise :class:`PrePowerCheckError` if an actuator that
    apply_pre_power_bindings will drive for ``sbc`` can't be opened.

    For power cycle, so a relay that would fail after power-off (e.g. no
    permission) is found while the board is still running. Read-only: the
    probe opens and closes the device without touching a channel.
    """
    from labctl.core.models import SamplePhase

    seen = set()
    for binding in _bindings_with_sample_phase(manager, sbc.id, SamplePhase.PRE_POWER):
        # Resolved first, as apply_pre_power_bindings does, so a binding
        # to a missing channel fails here rather than after power-off.
        try:
            actuator, channel = _resolve(manager, binding)
        except ActuationError as e:
            raise PrePowerCheckError(str(e)) from e
        if binding.desired_state not in (
            DesiredState.ASSERTED,
            DesiredState.RELEASED,
        ):
            continue
        if _get_channel_lock(channel.id).locked():
            raise PrePowerCheckError(
                f"actuator {actuator.name!r} channel {channel.channel_index} "
                f"for {binding.purpose!r} is busy (another operation in "
                f"flight)"
            )
        if actuator.id in seen:
            continue
        seen.add(actuator.id)
        outcome = probe_actuator(actuator)
        if outcome.result is not ProbeResult.OK:
            raise PrePowerCheckError(
                f"actuator {actuator.name!r} for {binding.purpose!r} can't "
                f"be used: {outcome.detail or outcome.result.value}"
            )


def apply_pre_power_bindings(manager, sbc) -> None:
    """Drive every pre_power binding on ``sbc`` to match its desired_state.

    Called BEFORE ``power_on`` / ``power_cycle`` so a held recovery_mode
    strap is in place before the device boots. No-op for SBCs with no
    pre_power bindings.

    Raises :class:`ActuationError` on any driver failure — power must
    NOT proceed without the strap in place.
    """
    from labctl.core.models import SamplePhase

    pre_bindings = _bindings_with_sample_phase(manager, sbc.id, SamplePhase.PRE_POWER)
    for binding in pre_bindings:
        actuator, channel = _resolve(manager, binding)
        if binding.desired_state == DesiredState.ASSERTED:
            target = binding.shape_active
        elif binding.desired_state == DesiredState.RELEASED:
            target = _opposite(binding.shape_active)
        else:
            # FOLLOWING_POWER — driven by the binding's own logic post-on.
            continue

        # Capture pre-write state for cycle_changed before the drive +
        # update_channel_state pair invalidates it.
        prior_state = channel.last_state
        with _channel_lock(channel.id):
            driving = False
            try:
                with open_driver_for(actuator) as driver:
                    driving = True
                    outcome = _drive(driver, channel.channel_index, target)
                    driving = False  # returned: recorded here, before the close
                    if outcome is not WriteOutcome.OK:
                        _audit_pre_power_apply(
                            manager,
                            binding,
                            actuator,
                            channel,
                            target,
                            ok=False,
                            error=outcome.value,
                        )
                        raise ActuationError(
                            f"pre_power binding {binding.purpose!r} on "
                            f"{binding.sbc_name!r}: {outcome.value}"
                        )
                    manager.update_channel_state(channel.id, target)
                    _audit_pre_power_apply(
                        manager,
                        binding,
                        actuator,
                        channel,
                        target,
                        ok=True,
                        cycle_changed=(prior_state != target),
                    )
            except BaseException as exc:
                if driving:  # the write raised (not the open or the close)
                    _audit_actuator_event(
                        manager,
                        "pre_power_apply",
                        binding,
                        actuator,
                        channel,
                        target,
                        extra={"desired_state": binding.desired_state.value},
                        **_raised(exc),
                    )
                raise


def boards_on_plug(manager, sbc) -> list:
    """``sbc`` and every other SBC on its plug outlet: switching the plug
    powers them all, so each one's straps must be set first."""
    boards = [sbc]
    plug = sbc.power_plug
    if plug is None:
        return boards
    for name in manager.sbcs_sharing_hardware(
        plug=(plug.plug_type.value, plug.address, plug.plug_index)
    ):
        if name != sbc.name:
            other = manager.get_sbc_by_name(name)
            if other is not None:
                boards.append(other)
    return boards


MAX_CYCLE_DELAY_SECONDS = 86400.0


def validate_cycle_delay(delay_s) -> None:
    """Raise ValueError unless ``delay_s`` is a number of seconds from 0
    to :data:`MAX_CYCLE_DELAY_SECONDS` (time.sleep can't take much more,
    and a cycle validates before it switches anything)."""
    try:
        ok = (
            not isinstance(delay_s, bool)
            and isinstance(delay_s, (int, float))
            and 0 <= float(delay_s) <= MAX_CYCLE_DELAY_SECONDS
        )
    except OverflowError:  # an int too large for a float
        ok = False
    if not ok:
        raise ValueError(
            f"delay must be a number of seconds from 0 to "
            f"{MAX_CYCLE_DELAY_SECONDS:g}, not {delay_s!r}"
        )


DEFAULT_CYCLE_DELAY_SECONDS = 3.0


class StoredCycleDelayError(ValueError):
    """The cycle delay stored for a board is out of range (it was stored
    before ``edit --cycle-delay`` checked the range)."""


def stored_cycle_delay(sbc) -> Optional[float]:
    """The board's stored power-cycle delay, or None when none is set.

    Raises :class:`StoredCycleDelayError` (a ValueError) when the stored
    value is out of range, so no path ever sleeps on it."""
    value = getattr(sbc, "power_cycle_delay_seconds", None)
    if value is None:
        return None
    try:
        validate_cycle_delay(value)
    except ValueError:
        raise StoredCycleDelayError(
            f"the cycle delay stored for {sbc.name!r} ({value!r}) is out of "
            f"range (0 to {MAX_CYCLE_DELAY_SECONDS:g} seconds); clear it with: "
            f"labctl edit {sbc.name} --cycle-delay -1"
        ) from None
    return float(value)


@dataclass(frozen=True)
class CycleDelay:
    """The delay a power cycle waits between off and on, from
    :func:`board_cycle_delay` (or :func:`cycle_delay_floor`): ``seconds``,
    and ``source`` naming the floor it came from (``"SBC minimum"``,
    ``"default minimum"``, or ``"minimum of '<board>' (on the same
    outlet)"``). ``board`` names the board whose minimum it is (None when
    the requested value is used). ``requested`` is the caller's value
    (None: omitted), and ``raised`` says it was below the floor."""

    seconds: float
    source: str
    requested: Optional[float] = None
    board: Optional[str] = None

    def from_other_board(self, sbc_name: str) -> bool:
        """Whether the delay is another outlet board's minimum."""
        return self.board is not None and self.board != sbc_name

    @property
    def raised(self) -> bool:
        return self.requested is not None and self.seconds > self.requested

    def raised_note(self) -> Optional[str]:
        """``"<requested>s is below the <source> of <seconds>s"`` when the
        requested value was raised, else None."""
        if not self.raised:
            return None
        return (
            f"{float(self.requested)}s is below the {self.source} of "
            f"{self.seconds}s"
        )


def cycle_delay_floor(manager, sbc, unreadable: Optional[list] = None) -> CycleDelay:
    """The minimum delay of a power cycle of ``sbc``.

    Each board's own floor is its stored delay, or
    :data:`DEFAULT_CYCLE_DELAY_SECONDS` if it has none. A cycle switches
    the board's plug outlet, so every board on it is cycled: the floor is
    the largest of their floors (``sbc``'s own on a tie), with ``source``
    naming it. Raises :class:`StoredCycleDelayError` when any of their
    stored delays is out of range, unless ``unreadable`` is a list: then
    the error's message is appended to it and that board counts as having
    no stored delay.
    """
    boards = (
        boards_on_plug(manager, sbc)
        if getattr(sbc, "power_plug", None) is not None
        else [sbc]
    )
    best: Optional[CycleDelay] = None
    for board in boards:  # sbc first
        try:
            stored = stored_cycle_delay(board)
        except StoredCycleDelayError as e:
            if board is not sbc:
                e = StoredCycleDelayError(
                    f"{e} ({board.name!r} shares {sbc.name!r}'s power outlet)"
                )
            if unreadable is None:
                raise e from None
            unreadable.append(str(e))
            stored = None
        kind = "minimum" if stored is not None else "default minimum"
        floor = stored if stored is not None else DEFAULT_CYCLE_DELAY_SECONDS
        if board is sbc:
            source = "SBC minimum" if stored is not None else "default minimum"
        else:
            source = f"{kind} of {board.name!r} (on the same outlet)"
        if best is None or floor > best.seconds:
            best = CycleDelay(floor, source, board=board.name)
    return best


def board_cycle_delay(manager, sbc, requested=None) -> CycleDelay:
    """The delay a power cycle of ``sbc`` waits between off and on, the
    same on every surface (CLI, MCP, REST, web), with its source.

    The floor is :func:`cycle_delay_floor` (the largest of the floors of
    the boards on ``sbc``'s outlet, each its stored delay or 3 s). With
    ``requested`` None the delay is the floor; otherwise ``requested``
    raised to the floor. Raises ValueError for a ``requested`` value out
    of range (negative included), and :class:`StoredCycleDelayError` for
    an out-of-range stored one.
    """
    if requested is not None:
        validate_cycle_delay(requested)
    floor = cycle_delay_floor(manager, sbc)
    if requested is None or float(requested) <= floor.seconds:
        return CycleDelay(floor.seconds, floor.source, requested, floor.board)
    return CycleDelay(float(requested), "requested", requested)


def _resolved_delay(manager, sbc, delay) -> float:
    """Seconds to wait for ``delay``: a :class:`CycleDelay` the caller got
    from :func:`board_cycle_delay` is used as is; anything else (a number
    or None) goes through it here, so no path skips the rule."""
    if isinstance(delay, CycleDelay):
        return delay.seconds
    return board_cycle_delay(manager, sbc, delay).seconds


@dataclass
class OutletWait:
    """What a power-on did about its outlet's cycle delay (#141, D027).

    A power-on of an outlet switched off less than its cycle delay ago
    (:func:`cycle_delay_floor`, counted from that power-off) waits for the
    rest of it, unless the caller skips the wait (``no_wait``). Pass one
    to :func:`power_on_with_bindings` to learn what happened: ``waited``
    is the seconds slept; ``delay`` the delay that applied (None: none was
    pending); ``no_wait`` whether the caller asked to skip the wait, and
    ``reason`` why; ``skipped`` the seconds of the delay that were left
    when it was skipped (None: nothing was skipped); ``unreadable`` why a
    stored delay couldn't be read (the delay then left it out); ``off_at``
    when the outlet had been switched off, as the wait began.
    """

    waited: float = 0.0
    skipped: Optional[float] = None
    delay: Optional[CycleDelay] = None
    no_wait: bool = False
    reason: Optional[str] = None
    unreadable: Optional[str] = None
    off_at: Optional[datetime] = None

    def details(self) -> dict:
        """The activity-stream details: the wait when a delay was pending,
        and a ``no_wait`` request (with its reason) even when nothing was
        left to skip, so the reason is on record."""
        out: dict = {}
        if self.delay is not None:
            out["wait_seconds"] = round(self.waited, 3)
            out["delay_seconds"] = self.delay.seconds
            out["delay_source"] = self.delay.source
        if self.no_wait:
            out["no_wait"] = True
            out["wait_skipped_seconds"] = round(self.skipped or 0.0, 3)
            if self.reason:
                out["no_wait_reason"] = self.reason
        if self.unreadable:
            out["delay_unreadable"] = self.unreadable
        return out

    def note(self) -> Optional[str]:
        """A sentence for the caller, or None when no delay was pending."""
        text = self._note()
        if text and self.unreadable:
            text += f" (a stored delay was left out: {self.unreadable})"
        return text

    def _note(self) -> Optional[str]:
        if self.delay is None:
            return None
        delay = f"the {self.delay.seconds}s cycle delay ({self.delay.source})"
        if self.skipped is not None:
            text = (
                f"skipped the last {self.skipped:.1f}s of {delay} since the "
                "outlet was switched off"
            )
            if self.waited:
                text = f"waited {self.waited:.1f}s, then {text}"
            return f"{text}: {self.reason}" if self.reason else text
        return (
            f"waited {self.waited:.1f}s for {delay} since the outlet was "
            "switched off"
        )


def _note_switch(manager, sbc, state: str, hold=None) -> None:
    """Record the switch of ``sbc``'s outlet for :func:`_wait_for_outlet`
    (an off with ``hold``'s delay and time, for a cycle). A failure to
    record is logged, never raised: the switch happened."""
    plug = getattr(sbc, "power_plug", None)
    record = getattr(manager, "record_outlet_switch", None)
    if plug is None or record is None:
        return
    try:
        if hold is None:
            record(plug, state)
        else:
            hold.at = timeutil.now()
            record(plug, state, at=hold.at, off_for=hold.seconds)
    except Exception:  # noqa: BLE001 - never fail a done switch
        logger.warning(
            "recording the power-%s of %r's outlet failed; the cycle delay "
            "after it may not be enforced",
            state,
            sbc.name,
            exc_info=True,
        )


@dataclass
class PowerTrace:
    """How far an operation on an outlet got, filled in as it goes, for
    :class:`labctl.power.board.PowerOutcome` (#38, D036)."""

    #: The step reached: ``check``, ``power_off``, ``straps``, ``power_on``.
    stage: str = "check"
    #: A command that switched the outlet, or may have, was sent.
    switched: bool = False
    #: The outlet as this operation left it: ``on``, ``off``, ``unknown``.
    state: str = "unknown"
    #: The boards on the outlet, the target first, once read.
    boards: list = field(default_factory=list)

    def switch(self, step: str, state: str, command: Callable[[], bool]) -> bool:
        """``command()``, which switches the outlet ``state``. One that
        reports failure may have switched it all the same (Tasmota and
        Shelly report a timeout so); a RuntimeError other than
        PowerOutcomeUnknownError says that nothing was switched. Anything
        else (a reply that can't be made sense of) says neither."""
        self.stage = step
        try:
            ok = command()
        except PowerOutcomeUnknownError as e:
            self.switched, self.state = True, e.state.value
            raise
        except RuntimeError:
            raise
        except BaseException:
            self.switched, self.state = True, "unknown"
            raise
        self.switched, self.state = True, (state if ok else "unknown")
        return ok


def _switch_off(manager, sbc, controller, hold=None, trace=None) -> bool:
    """``controller.power_off()``, recorded as the outlet's last power-off
    whatever the outcome: a failed or unconfirmed off may still have
    switched (Tasmota and Shelly report a timeout as False, Kasa raises
    PowerOutcomeUnknownError), and the cost of a wrong record is only a
    wait on the next power-on. ``hold`` (from :func:`_cycle_hold`) stores
    a cycle's delay with it: a separate power-on meanwhile waits for it
    too."""
    try:
        return (trace or PowerTrace()).switch("power_off", "off", controller.power_off)
    finally:
        _note_switch(manager, sbc, "off", hold)


def _stored_outlet(manager, sbc) -> Optional[tuple]:
    """The outlet ``sbc`` is on in the database now (``()``: none); None if
    that can't be read, or the board was deleted (which stops a caller
    whose claim is checked)."""
    from labctl.core.manager import plug_outlet_key

    try:
        fresh = manager.get_sbc_by_name(sbc.name)
        if fresh is None:
            return None
        return plug_outlet_key(fresh.power_plug) if fresh.power_plug else ()
    except Exception:  # noqa: BLE001 - the claim check decides then
        logger.warning("reading %r's power plug failed", sbc.name, exc_info=True)
        return None


@contextmanager
def _one_cycle_at_a_time(sbc):
    """Around a whole cycle or recovery of ``sbc``: refuse it while another
    process or thread has one of the same outlet running."""
    from labctl.core.manager import plug_outlet_key
    from labctl.power.outlet_lock import OutletLocked, outlet_lock

    plug = getattr(sbc, "power_plug", None)
    if plug is None:  # nothing to key it by
        yield
        return
    try:
        with outlet_lock(plug_outlet_key(plug)):
            yield
    except OutletLocked:
        raise OutletBusyError(sbc.name) from None


@dataclass
class _Hold:
    seconds: float
    at: Optional[datetime] = None
    outlet: Optional[tuple] = None  # _stored_outlet before the power-off


@contextmanager
def _cycle_hold(manager, sbc, seconds: float):
    """Around a whole cycle, its off to its on: the off is stored with the
    cycle's delay (``off_for``), which holds a separate power-on meanwhile.
    When the cycle is over (its on recorded, or it failed or was
    interrupted), the hold ends, so a later power-on waits only the
    outlet's cycle delay. It ends only the hold of this cycle's own off: a
    newer off (another cycle) keeps its own. A failure to end it is
    logged, never raised."""
    hold = _Hold(float(seconds), outlet=_stored_outlet(manager, sbc))
    try:
        yield hold
    finally:
        plug = getattr(sbc, "power_plug", None)
        end = getattr(manager, "end_outlet_hold", None)
        if plug is not None and end is not None and hold.at is not None:
            try:
                end(plug, hold.at)
            except Exception:  # noqa: BLE001 - never fail the cycle here
                logger.warning(
                    "ending the off-time hold on %r's outlet failed",
                    sbc.name,
                    exc_info=True,
                )


def _switch_on(manager, sbc, controller, trace=None) -> bool:
    """``controller.power_on()``, recorded only when confirmed: an on that
    may not have happened leaves the last power-off pending."""
    ok = (trace or PowerTrace()).switch("power_on", "on", controller.power_on)
    if ok:
        _note_switch(manager, sbc, "on")
    return ok


#: How many power-offs a power-on waits out before giving up: each is a
#: cycle sent while it waited (a plain power-off ends the wait at once).
_MAX_OUTLET_WAITS = 10


def _wait_for_outlet(manager, sbc, wait: OutletWait, no_wait, sleep_fn, on_wait):
    """Wait out the rest of ``sbc``'s outlet cycle delay since its last
    power-off (#141, D027), filling in ``wait``; with ``no_wait``, record
    what was left instead of waiting.

    The wait is the outlet's cycle delay, or the delay of the power cycle
    that sent the off if longer (a cycle in progress elsewhere). After each
    sleep it looks again. A power cycle sent meanwhile starts the wait
    again (up to :data:`_MAX_OUTLET_WAITS` times); a plain power-off sent
    meanwhile raises ActuationError, nothing switched: it was asked for
    after this power-on, and switching on would undo it. A stored delay out of range is
    left out (as if the board had none), and ``wait.unreadable`` says why:
    an error here would leave the board off, with no way past it on the
    surfaces without ``no_wait``."""
    pending = getattr(manager, "outlet_pending_off", None)
    plug = getattr(sbc, "power_plug", None)
    if pending is None or plug is None:
        return
    seen = None
    for _ in range(_MAX_OUTLET_WAITS):
        try:
            off = pending(plug)
        except Exception as e:  # noqa: BLE001 - e.g. sqlite "database is locked"
            raise ActuationError(
                f"can't read when {sbc.name!r}'s outlet was last switched "
                f"off, so the cycle delay can't be kept: {e}"
            ) from e
        if not isinstance(off, tuple) or not isinstance(off[0], datetime):
            return  # none pending (or a stand-in manager without the table)
        off_at, off_for = off
        wait.off_at = wait.off_at or off_at
        if off_at == seen:
            return
        if seen is not None and off_for is None:
            # Asked for after this power-on: switching on would undo it.
            raise ActuationError(
                f"{sbc.name!r}'s outlet was switched off again while this "
                "power-on waited out its cycle delay; it was left off"
            )
        seen = off_at
        unreadable: list = []
        floor = cycle_delay_floor(manager, sbc, unreadable)
        if unreadable:
            wait.unreadable = "; ".join(unreadable)
        if isinstance(off_for, (int, float)) and off_for > floor.seconds:
            floor = CycleDelay(float(off_for), "the power cycle that switched it off")
        elapsed = (timeutil.now() - off_at).total_seconds()
        # A clock set back makes elapsed negative: wait the whole delay.
        remaining = floor.seconds - max(elapsed, 0.0)
        if remaining <= 0:
            return
        wait.delay = floor
        if no_wait:
            wait.skipped = remaining
            return
        if on_wait is not None:
            on_wait(remaining, floor)
        (sleep_fn or time.sleep)(remaining)
        wait.waited += remaining
    raise ActuationError(
        f"{sbc.name!r}'s outlet kept being power-cycled while this power-on "
        f"waited ({_MAX_OUTLET_WAITS} times); it was not switched on"
    )


def check_power_on(manager, sbc) -> list:
    """Check the pre_power relays of ``sbc`` and of every board sharing
    its plug outlet; return those boards. Raises
    :class:`PrePowerCheckError` (naming a sharer) before anything is
    switched."""
    boards = boards_on_plug(manager, sbc)
    for board in boards:
        try:
            check_pre_power_actuators(manager, board)
        except PrePowerCheckError as e:
            if board is sbc:
                raise
            raise PrePowerCheckError(
                f"{e} ({board.name!r} shares {sbc.name!r}'s power outlet)"
            ) from e
    return boards


def _names_left_off(names: list[str]) -> str:
    board, *others = names
    if not others:
        return f"{board!r} was left powered off"
    return (
        f"{board!r} and the boards sharing its outlet "
        f"({', '.join(repr(n) for n in others)}) were left powered off"
    )


def _left_off(sbc, boards) -> str:
    return _names_left_off([sbc.name] + [b.name for b in boards if b is not sbc])


def _monitor_saw_on(manager, sbc, off_at: datetime) -> bool:
    """Whether the health monitor has seen ``sbc`` on since its power-off at
    ``off_at`` and any recorded since: switched on without labctl."""
    from labctl.core.manager import MONITOR_LAG_SECONDS

    pending = manager.outlet_pending_off(sbc.power_plug)
    if pending is not None:
        off_at = max(off_at, pending[0])
    fresh = manager.get_sbc_by_name(sbc.name)
    at = timeutil.from_db(fresh.last_power_at)
    return (
        (fresh.last_power_state or "").lower() == "on"
        and at is not None
        and (at - off_at).total_seconds() > MONITOR_LAG_SECONDS
    )


def left_off_error(
    manager, sbc, what: str, reason: str, off_at: Optional[datetime], boards=None
) -> PowerLeftOffError:
    """The :class:`PowerLeftOffError` for ``what``, an operation that
    switched ``sbc`` off at ``off_at`` and stops there, with how its outlet
    is now: on only if a later power-on is recorded (a missing record of the
    power-off doesn't count as one), or the monitor has seen it on since.
    ``boards`` are those switched off, if the caller knows them. Works
    without a readable database, which may be the ``reason``: it then names
    ``sbc`` alone, as off."""
    if boards is None:
        try:
            boards = boards_on_plug(manager, sbc)
        except Exception:  # noqa: BLE001 - only words the error
            logger.warning(
                "reading the boards on %r's outlet failed", sbc.name, exc_info=True
            )
            boards = [sbc]
    names = [b.name for b in boards]
    state = "off"
    on_since = getattr(manager, "outlet_on_since", None)
    if on_since is not None and off_at is not None:
        try:
            if on_since(sbc.power_plug, off_at) is True or _monitor_saw_on(
                manager, sbc, off_at
            ):
                state = "on"
        except Exception:  # noqa: BLE001 - only words the error
            logger.warning(
                "reading the last switch of %r's outlet failed", sbc.name, exc_info=True
            )
    return PowerLeftOffError(what, names, reason, state, off_at)


def left_off_before_reboot(
    manager, sbc, action: str, reason: str, off_at: Optional[datetime]
) -> PowerLeftOffError:
    """For a card write that switched ``sbc`` off at ``off_at`` and won't
    switch it on again (``action``, the reboot it leaves out), its caller
    having lost the board meanwhile: record that, as for a cycle that
    stopped, and return the error that says so."""

    def run(switching):
        what = f"{action} of {sbc.name!r}".replace("_", " ")
        raise left_off_error(manager, sbc, what, reason, off_at)

    try:
        # Literal actions: the custody tests check each is classified.
        if action == "power_on":
            _run_on_outlet(manager, sbc, "power_on", run)
        else:
            _run_on_outlet(manager, sbc, "power_cycle", run)
    except PowerLeftOffError as e:
        return e
    raise AssertionError("unreachable")


def _check_claim_mid_cycle(manager, what: str, sbc, claim_check, hold, boards):
    """After a cycle's delay, before anything more is driven or switched:
    raise :class:`PowerLeftOffError` if ``claim_check()`` gives a reason
    why the caller may no longer change the board, or if its power plug was
    changed meanwhile: the claims checked are then those on the new outlet,
    but the cycle would switch the old one. ``hold`` has the time of the
    cycle's power-off, ``boards`` those it switched off."""
    reason = claim_check() if claim_check is not None else None
    if not reason:
        now = _stored_outlet(manager, sbc)
        if now != hold.outlet and None not in (now, hold.outlet):
            reason = (
                f"the power plug of {sbc.name!r} was changed meanwhile, and the "
                "outlet it was on may be another board's now"
            )
    if reason:
        raise left_off_error(manager, sbc, what, reason, hold.at, boards)


def _apply_pre_power(manager, boards) -> None:
    """apply_pre_power_bindings for each board, with a busy channel
    (another verb in flight in this process) reported as an
    :class:`ActuationError` like any other strap failure."""
    try:
        for board in boards:
            apply_pre_power_bindings(manager, board)
    except ChannelBusyError as e:
        raise ActuationError(str(e)) from e


@contextmanager
def _left_off_if_strap_fails(sbc, boards):
    """Around setting a strap once the outlet is off: a failure says the
    boards were left off (they aren't powered on without their straps)."""
    try:
        yield
    except (ActuationError, ChannelBusyError) as e:
        raise ActuationError(f"{e}; {_left_off(sbc, boards)}") from e


def _apply_after_power_off(manager, sbc, boards) -> None:
    """_apply_pre_power once the outlet is off."""
    with _left_off_if_strap_fails(sbc, boards):
        _apply_pre_power(manager, boards)


def _check_plug_unchanged(manager, sbc) -> None:
    """After a wait: refuse if ``sbc``'s plug was changed meanwhile (the
    controller in hand would switch the old outlet)."""
    from labctl.core.manager import plug_outlet_key

    fresh = manager.get_sbc_by_name(sbc.name)
    plug = getattr(fresh, "power_plug", None)
    if plug is None or plug_outlet_key(plug) != plug_outlet_key(sbc.power_plug):
        raise ActuationError(
            f"{sbc.name!r}'s power plug changed while this power-on waited out "
            "its cycle delay; nothing was switched"
        )


def power_on_with_bindings(
    manager,
    sbc,
    controller,
    *,
    skip_sharers=frozenset(),
    no_wait: bool = False,
    reason: Optional[str] = None,
    wait: Optional[OutletWait] = None,
    sleep_fn=None,
    on_wait=None,
    after_wait=None,
    trace: Optional[PowerTrace] = None,
) -> bool:
    """Drive the pre_power bindings of ``sbc`` (and of any board sharing
    its plug outlet), then power it on.

    Every path that powers a board on goes through here (or
    :func:`power_cycle_with_bindings`) so a strap is in its desired state
    whichever interface did it (issue #36). The relays are checked before
    any is driven; :class:`ActuationError` (a
    :class:`PrePowerCheckError` from the check) means power wasn't
    switched. Returns the controller's result otherwise.

    If the outlet was switched off less than its cycle delay ago, it waits
    for the rest of the delay after the relay check (#141, D027), calling
    ``on_wait(seconds, delay)`` first; ``no_wait`` skips the wait, with
    ``reason`` (why) recorded. The surfaces decide whether a reason is
    required. ``wait`` (an :class:`OutletWait`) is filled in with what
    happened; the activity-stream event carries it too. After a wait,
    the relays are checked again (they may have changed meanwhile), and
    ``after_wait()`` is called (also if the wait ended in a refusal, which
    a lost claim may explain), which may raise to stop the power-on (a
    surface's claim check: the caller may have lost the board meanwhile;
    :class:`PowerLeftOffError` if the caller had switched it off itself).
    ``trace`` is filled in with how far it got.
    """
    trace = trace if trace is not None else PowerTrace()
    wait = wait if wait is not None else OutletWait()
    wait.no_wait = bool(no_wait)
    wait.reason = (reason or None) if no_wait else None

    def check_claim():
        try:
            if wait.waited and after_wait is not None:
                after_wait()
        except sqlite3.Error as e:
            raise ActuationError(
                f"can't check the claim on {sbc.name!r} after waiting out its "
                f"outlet's cycle delay: {e}; nothing was switched"
            ) from e

    def run(switching):
        boards = check_power_on(manager, sbc)
        try:
            _wait_for_outlet(manager, sbc, wait, no_wait, sleep_fn, on_wait)
        except ActuationError:
            # E.g. switched off again meanwhile: by a new holder, say so.
            check_claim()
            raise
        if wait.waited:
            check_claim()
            _check_plug_unchanged(manager, sbc)
            boards = check_power_on(manager, sbc)
        trace.boards = [b.name for b in boards]
        trace.stage = "straps"
        _apply_pre_power(manager, boards)
        switching()
        return _switch_on(manager, sbc, controller, trace)

    return _run_on_outlet(
        manager,
        sbc,
        "power_on",
        run,
        skip_sharers=skip_sharers,
        late_details=wait.details,
    )


def power_off_board(
    manager, sbc, controller, *, skip_sharers=frozenset(), trace=None
) -> bool:
    """Power ``sbc`` off and record it. Every path that powers a board off
    (other than inside a cycle or recovery, recorded as such) goes
    through here, so the activity stream has it whatever the front end.
    Returns the controller's result. ``skip_sharers`` names boards on the
    outlet not to record here: ``power-all`` switches (and records) them
    itself later in its loop."""

    def run(switching):
        switching()
        return _switch_off(manager, sbc, controller, trace=trace)

    return _run_on_outlet(manager, sbc, "power_off", run, skip_sharers=skip_sharers)


def _target(manager, sbc):
    """The activity-stream target for ``sbc`` (#57)."""
    from labctl.core.audit import Target

    return Target(getattr(manager, "db", None), sbc)


def _run_on_outlet(
    manager,
    sbc,
    action,
    fn,
    *,
    sharer_action=None,
    skip_sharers=frozenset(),
    late_details=None,
    **details,
):
    """Run ``fn(switching)``, recorded as ``action`` on ``sbc``. ``fn``
    calls ``switching()`` just before it first switches the plug outlet;
    from then on the boards sharing the outlet were switched too, so
    each gets the same result as ``sharer_action`` (default ``action``)
    with ``via=<sbc>`` (#57, :meth:`Target.run_shared`). A refusal before
    that records nothing on them: their power was never touched. When
    ``fn`` raises :class:`PowerLeftOffError` the events carry
    ``left_off`` (and why, and the power state), which custody counts as
    such (#143); they go to the sharing boards too, also for a power-on
    that was stopped, since the caller had switched them off."""
    left_off: dict = {}

    def sharers() -> list[SBC]:
        return [b for b in boards_on_plug(manager, sbc) if b.name not in skip_sharers]

    def run(switching):
        try:
            return fn(switching)
        except PowerLeftOffError as e:
            left_off.update(
                left_off=e.state == "off",
                left_off_reason=e.reason,
                power_state=e.state,
            )
            if e.off_at is not None:
                left_off["off_at"] = timeutil.to_db(e.off_at)
            switching()
            raise

    def late() -> dict:
        return {**(late_details() if late_details else {}), **left_off}

    return _target(manager, sbc).run_shared(
        action,
        run,
        sharers,
        sharer_action=sharer_action,
        late_details=late,
        **details,
    )


def power_cycle_with_bindings(
    manager,
    sbc,
    controller,
    delay_s=None,
    *,
    sleep_fn=None,
    claim_check=None,
    trace: Optional[PowerTrace] = None,
) -> bool:
    """Power-cycle ``sbc``: off, wait, drive pre_power bindings (its own
    and those of any board sharing its plug outlet), on.

    ``delay_s`` is a :class:`CycleDelay` from :func:`board_cycle_delay`
    (used as is), or a number or None, which goes through it here: the
    largest of the floors of the boards on the outlet (each its stored
    delay, or 3 s) is the minimum, and None means that minimum.

    Before anything is switched: a bad ``delay_s`` or stored delay raises
    ValueError, another cycle of the outlet in progress
    :class:`OutletBusyError`, and
    a pre_power relay that can't be opened or is busy raises
    :class:`PrePowerCheckError`, so the board keeps running. After
    power-off, a strap that can't be applied raises :class:`ActuationError`
    saying the board was left off (it is not powered on without its
    strap). A plug failure raises RuntimeError. Returns the result of
    power_on.

    ``claim_check()`` is called after the delay, before a strap is driven
    or power comes back; it returns None to go on, or the reason why the
    caller may no longer change the board
    (:meth:`ClaimKeepalive.confirm`). With a reason the board is left
    off and :class:`PowerLeftOffError` raised (#143, D033). ``trace`` is
    filled in with how far it got.
    """
    trace = trace if trace is not None else PowerTrace()
    delay_s = _resolved_delay(manager, sbc, delay_s)
    what = f"power cycle of {sbc.name!r}"

    def run(switching):
        boards = check_power_on(manager, sbc)
        trace.boards = [b.name for b in boards]
        switching()
        with _cycle_hold(manager, sbc, delay_s) as hold:
            with cycle_step(what, "off"):
                if not _switch_off(manager, sbc, controller, hold, trace):
                    raise PowerOffFailedError(f"power_off failed on {sbc.name!r}")
            (sleep_fn or time.sleep)(delay_s)
            _check_claim_mid_cycle(manager, what, sbc, claim_check, hold, boards)
            trace.stage = "straps"
            _apply_after_power_off(manager, sbc, boards)
            with cycle_step(what, "on"):
                return _switch_on(manager, sbc, controller, trace)

    def run_alone(switching):
        with _one_cycle_at_a_time(sbc):
            return run(switching)

    return _run_on_outlet(
        manager, sbc, "power_cycle", run_alone, delay_seconds=float(delay_s)
    )


def _recovery(
    manager,
    sbc,
    controller,
    delay_s,
    sleep_fn,
    action,
    set_strap,
    claim_check,
    trace,
):
    """The recovery composites: probe, off, wait, ``claim_check`` (as in
    :func:`power_cycle_with_bindings`), ``set_strap`` the recovery_mode
    binding, on. Recorded once as ``action`` on ``sbc``,
    and as a ``power_cycle`` on boards sharing its outlet."""
    # The board's stored delay is the minimum; an out-of-range one raises
    # ValueError before anything is touched.
    delay_s = _resolved_delay(manager, sbc, delay_s)
    what = f"{action} of {sbc.name!r}"
    trace = trace if trace is not None else PowerTrace()

    def run(switching):
        binding = manager.get_binding_by_target(sbc.id, "recovery_mode")
        if binding is None:
            raise ActuationError(f"no 'recovery_mode' binding on {sbc.name!r}")
        try:
            _require_shape(binding, ShapeMode.LATCH, action)
        except BindingShapeError as e:  # set_strap would refuse it, too late
            raise ActuationError(str(e)) from e
        actuator, _channel = _resolve(manager, binding)

        # 0. Pre-flight probe. Abort before any power transition.
        outcome = probe_actuator(actuator)
        if outcome.result is not ProbeResult.OK:
            raise ActuationError(
                f"pre-flight probe failed on {actuator.name!r}: "
                f"{outcome.result.value} ({outcome.detail or 'no detail'})"
            )
        # The power-on step also drives the SBC's other pre_power bindings,
        # and those of boards sharing its outlet.
        boards = check_power_on(manager, sbc)
        trace.boards = [b.name for b in boards]

        # 1. Power off.
        switching()
        with _cycle_hold(manager, sbc, delay_s) as hold:
            with cycle_step(what, "off"):
                switched = _switch_off(manager, sbc, controller, hold, trace)
            if not switched:
                raise ActuationError(f"power_off failed on {sbc.name!r}")
            # 2. Settling delay.
            (sleep_fn or time.sleep)(delay_s)
            _check_claim_mid_cycle(manager, what, sbc, claim_check, hold, boards)
            # 3. Engage or release the recovery strap.
            trace.stage = "straps"
            with _left_off_if_strap_fails(sbc, boards):
                set_strap(manager, binding)
            # 4. Power on (re-applies the strap via apply_pre_power_bindings).
            _apply_after_power_off(manager, sbc, boards)
            with cycle_step(what, "on"):
                switched = _switch_on(manager, sbc, controller, trace)
        if not switched:
            raise ActuationError(f"power_on failed on {sbc.name!r}")

    def run_alone(switching):
        with _one_cycle_at_a_time(sbc):
            run(switching)

    _run_on_outlet(
        manager,
        sbc,
        action,
        run_alone,
        sharer_action="power_cycle",
        delay_seconds=float(delay_s),
    )


def enter_recovery(
    manager,
    sbc,
    controller,
    *,
    delay_s=None,
    sleep_fn=None,
    claim_check=None,
    trace: Optional[PowerTrace] = None,
) -> None:
    """Power-aware "enter USB Force Recovery (or equivalent)" composite.

    Sequence (see SPEC_actuators.md §"Composite, power-aware operations"):

      0. Pre-flight probe every actuator we'll touch — abort BEFORE
         power_off if any is unreachable.
      1. power_off
      2. sleep the delay: ``delay_s`` as for
         :func:`power_cycle_with_bindings` (the largest floor among the
         boards on the outlet is the minimum; ValueError before step 0 if a
         stored delay or ``delay_s`` is out of range), then
         ``claim_check`` as there: a reason leaves the board off, the
         strap untouched, and raises :class:`PowerLeftOffError`
      3. actuate recovery_mode  → desired=asserted, strap engaged
      4. power_on (consults pre_power bindings; idempotent for the
         strap we just engaged)
    """
    _recovery(
        manager,
        sbc,
        controller,
        delay_s,
        sleep_fn,
        "enter_recovery",
        actuate_binding,
        claim_check,
        trace,
    )


def exit_recovery(
    manager,
    sbc,
    controller,
    *,
    delay_s=None,
    sleep_fn=None,
    claim_check=None,
    trace: Optional[PowerTrace] = None,
) -> None:
    """Power-aware "leave recovery" composite.

    Same shape as :func:`enter_recovery` but releases the strap.
    """
    _recovery(
        manager,
        sbc,
        controller,
        delay_s,
        sleep_fn,
        "exit_recovery",
        release_binding,
        claim_check,
        trace,
    )


# ---------------------------------------------------------------------------
# Daemon-start safe drive
# ---------------------------------------------------------------------------


def apply_safe_drive_on_startup(manager) -> dict:
    """Reconcile every actuator channel against its binding's desired_state.

    On daemon start every channel is evaluated:

      * No binding for channel              → drive to default_state.
      * Binding desired_state=released       → drive to default_state.
      * Binding desired_state=asserted       → LEAVE ALONE, warn.
      * Binding desired_state=following_power → leave alone (driven later
        by power_on consulting pre_power bindings).

    The "leave alone" path is the keystone: a recovery_mode strap held
    mid-flash MUST survive daemon restarts. Snapping it to default_state
    would drop the flash. The warning is the operator's signal that
    something was mid-operation when the daemon went down.

    Returns a dict summarising what happened (test/observability hook).
    """
    bindings_by_channel: dict[int, Binding] = {
        b.actuator_channel_id: b for b in manager.list_bindings()
    }

    held: list[dict] = []
    drove: list[dict] = []
    failed: list[dict] = []

    for actuator in manager.list_actuators():
        _safe_drive_one_actuator(
            manager,
            actuator,
            bindings_by_channel,
            held=held,
            drove=drove,
            failed=failed,
        )

    summary = {"held": held, "drove": drove, "failed": failed}
    _audit_safe_drive(manager, summary, ok=not failed)
    return summary


def _safe_drive_one_actuator(
    manager,
    actuator: Actuator,
    bindings_by_channel: dict[int, Binding],
    *,
    held: list[dict],
    drove: list[dict],
    failed: list[dict],
) -> None:
    """Reconcile one actuator's channels; appends to held/drove/failed.

    Skips entirely if the actuator can't be opened (logs a warning). For
    each channel: leave alone if its binding is held, otherwise drive
    to the channel's default_state.
    """
    try:
        cm = open_driver_for(actuator)
        driver = cm.__enter__()
    except Exception as e:  # noqa: BLE001
        logger.warning("safe-drive: cannot open %s: %s", actuator.name, e)
        return
    try:
        for ch in actuator.channels:
            binding = bindings_by_channel.get(ch.id)
            if binding is not None and binding.desired_state in (
                DesiredState.ASSERTED,
                DesiredState.FOLLOWING_POWER,
            ):
                held.append(
                    {
                        "actuator": actuator.name,
                        "channel": ch.channel_index,
                        "purpose": binding.purpose,
                        "desired_state": binding.desired_state.value,
                    }
                )
                logger.warning(
                    "safe-drive: leaving %s[%d] alone " "(binding %s desired=%s)",
                    actuator.name,
                    ch.channel_index,
                    binding.purpose,
                    binding.desired_state.value,
                )
                continue

            target = ch.default_state
            outcome = _drive(driver, ch.channel_index, target)
            if outcome is WriteOutcome.OK:
                manager.update_channel_state(ch.id, target)
                drove.append(
                    {
                        "actuator": actuator.name,
                        "channel": ch.channel_index,
                        "target": target.value,
                    }
                )
            else:
                failed.append(
                    {
                        "actuator": actuator.name,
                        "channel": ch.channel_index,
                        "outcome": outcome.value,
                    }
                )
                logger.warning(
                    "safe-drive: write to %s[%d] returned %s",
                    actuator.name,
                    ch.channel_index,
                    outcome.value,
                )
    finally:
        cm.__exit__(None, None, None)
