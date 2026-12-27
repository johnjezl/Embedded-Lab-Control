"""
Power for a board, as one operation with one kind of result (#38, D036).

Everything that switches a board's power goes through :class:`BoardPower`:
it makes the plug's controller, and runs the operations of
:mod:`labctl.actuators.runtime`, which set the ``pre_power`` relays of
every board on the outlet, keep the cycle delay (D027), check the claim
(D033) and record what happened. Each returns a :class:`PowerOutcome`,
which a front end only puts into its own words.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from functools import cached_property
from typing import TYPE_CHECKING, AbstractSet, Any, Callable, Optional, Union

from labctl.actuators import runtime
from labctl.actuators.runtime import CycleDelay, OutletWait, PowerTrace
from labctl.power.base import PowerController, PowerOutcomeUnknownError, PowerState

if TYPE_CHECKING:
    from labctl.core.manager import ResourceManager
    from labctl.core.models import SBC

logger = logging.getLogger(__name__)

#: Asked whether the caller may still change the board: None, or why not.
ClaimCheck = Callable[[], Optional[str]]
#: Seconds, ``runtime.board_cycle_delay``'s result, or None: the minimum.
Delay = Union[CycleDelay, float, None]

# PowerOutcome.code: why it isn't ok.
REFUSED = "refused"  # before the outlet was switched: the board is as it was
BUSY = "busy"  # likewise: another cycle of the outlet is running
CLAIM_LOST = "claim_lost"  # refused after a power-on's wait: see `refusal`
LEFT_OFF = "left_off"  # the claim was lost with the board off (D033)
UNCONFIRMED = "unconfirmed"  # a command was sent, its effect isn't known (D024)
NOT_DONE = "not_done"  # the plug reported failure, without a reason
FAILED = "failed"  # any other failure; `switched` and `state` say how far


@dataclass
class PowerOutcome:
    """What a power operation on a board did."""

    action: str  # check, power_on, power_off, power_cycle, enter_recovery, ...
    board: str
    ok: bool
    #: Whether the outlet was switched, or may have been (for LEFT_OFF also
    #: by the caller itself, before the operation).
    switched: bool
    #: The outlet as the operation left it: ``on``, ``off`` or ``unknown``
    #: (also when it wasn't switched: nobody looked).
    state: str
    #: The board, then those sharing its outlet (the board alone when the
    #: operation didn't get as far as reading them).
    boards: list[str]
    #: Where it stopped: ``check``, ``power_off``, ``straps``, ``power_on``.
    #: None if it is ok.
    stage: Optional[str] = None
    error: Optional[str] = None
    code: Optional[str] = None
    #: Why the board was left off (LEFT_OFF).
    reason: Optional[str] = None
    #: The surface's own refusal, from its ``after_wait`` (CLAIM_LOST).
    refusal: Any = None
    #: What a power-on did about the outlet's cycle delay (D027).
    wait: OutletWait = field(default_factory=OutletWait)
    cause: Optional[Exception] = field(default=None, repr=False)

    @property
    def left_off(self) -> bool:
        """The claim was lost while the operation had the board off. With
        ``state`` ``on``, someone has switched it on since."""
        return self.code == LEFT_OFF

    @property
    def boards_left_off(self) -> list[str]:
        return self.boards if self.left_off and self.state == "off" else []

    def raise_for_run(self) -> None:
        """Raise RuntimeError unless ok, for a boot test's run: it records
        the message, and looks at the type or the cause."""
        if self.ok:
            return
        if isinstance(self.cause, RuntimeError):
            raise self.cause
        raise RuntimeError(self.error) from self.cause


class BoardPower:
    """The power of ``sbc``, which must have a power plug."""

    def __init__(self, manager: ResourceManager, sbc: SBC) -> None:
        self.manager = manager
        self.sbc = sbc
        #: How far the last operation got: an operation that raised has it
        #: nowhere else.
        self.trace = PowerTrace()

    @cached_property
    def controller(self) -> PowerController:
        """The plug's controller. An operation reports a failure to make it
        as its outcome."""
        return PowerController.from_plug(self.sbc.power_plug)

    def read_state(self) -> PowerState:
        """What the outlet reads now, UNKNOWN if it can't be read. (An
        outcome's ``state`` is what the operation left it at.)"""
        try:
            return self.controller.get_state()
        except Exception as e:  # noqa: BLE001 - whatever switched it worked
            logger.warning("reading %r's outlet failed: %s", self.sbc.name, e)
            return PowerState.UNKNOWN

    def check(self) -> PowerOutcome:
        """Whether the relays that a power-on or cycle would set can be:
        those of every board on the outlet. Switches nothing, and records
        nothing. (The cycle delay is checked by ``runtime.board_cycle_delay``.)"""

        def run(trace):
            boards = runtime.check_power_on(self.manager, self.sbc)
            trace.boards = [b.name for b in boards]
            return True

        return self._outcome("check", run)

    def on(
        self,
        *,
        no_wait: bool = False,
        reason: Optional[str] = None,
        sleep_fn: Optional[Callable[[float], None]] = None,
        on_wait: Optional[Callable[[float, CycleDelay], None]] = None,
        after_wait: Optional[Callable[[], None]] = None,
        claim_check: Optional[ClaimCheck] = None,
        skip_sharers: AbstractSet[str] = frozenset(),
    ) -> PowerOutcome:
        """Power on, after the rest of the outlet's cycle delay
        (:func:`runtime.power_on_with_bindings`). ``claim_check``, in place
        of ``after_wait``, is for a caller that had switched the board off
        itself: as in :meth:`cycle`, a reason from it leaves the board
        off."""
        wait = OutletWait()
        if claim_check is not None:

            def after_wait():
                reason = claim_check()
                if reason:
                    what = f"power-on of {self.sbc.name!r}"
                    raise runtime.left_off_error(
                        self.manager, self.sbc, what, reason, wait.off_at
                    )

        return self._outcome(
            "power_on",
            lambda trace: runtime.power_on_with_bindings(
                self.manager,
                self.sbc,
                self.controller,
                skip_sharers=skip_sharers,
                no_wait=no_wait,
                reason=reason,
                wait=wait,
                sleep_fn=sleep_fn,
                on_wait=on_wait,
                after_wait=after_wait,
                trace=trace,
            ),
            wait=wait,
        )

    def off(self, *, skip_sharers: AbstractSet[str] = frozenset()) -> PowerOutcome:
        """Power off (:func:`runtime.power_off_board`)."""
        outcome = self._outcome(
            "power_off",
            lambda trace: runtime.power_off_board(
                self.manager,
                self.sbc,
                self.controller,
                skip_sharers=skip_sharers,
                trace=trace,
            ),
        )
        try:
            boards = runtime.boards_on_plug(self.manager, self.sbc)
            outcome.boards = [b.name for b in boards]
        except Exception:  # noqa: BLE001 - never lose the result of the switch
            logger.warning(
                "reading the boards on %r's outlet failed", self.sbc.name, exc_info=True
            )
        return outcome

    def cycle(
        self,
        delay: Delay = None,
        *,
        sleep_fn: Optional[Callable[[float], None]] = None,
        claim_check: Optional[ClaimCheck] = None,
    ) -> PowerOutcome:
        """Off, wait, straps, on
        (:func:`runtime.power_cycle_with_bindings`). ``delay`` is a
        CycleDelay from ``board_cycle_delay``, or seconds, or None for the
        outlet's minimum."""
        return self._outcome(
            "power_cycle",
            lambda trace: runtime.power_cycle_with_bindings(
                self.manager,
                self.sbc,
                self.controller,
                delay,
                sleep_fn=sleep_fn,
                claim_check=claim_check,
                trace=trace,
            ),
        )

    def enter_recovery(
        self, delay: Delay = None, *, claim_check: Optional[ClaimCheck] = None
    ) -> PowerOutcome:
        """A cycle that engages the recovery strap
        (:func:`runtime.enter_recovery`)."""
        return self._recovery("enter_recovery", delay, claim_check)

    def exit_recovery(
        self, delay: Delay = None, *, claim_check: Optional[ClaimCheck] = None
    ) -> PowerOutcome:
        """A cycle that releases the recovery strap
        (:func:`runtime.exit_recovery`)."""
        return self._recovery("exit_recovery", delay, claim_check)

    def _recovery(self, action: str, delay, claim_check) -> PowerOutcome:
        composite = getattr(runtime, action)

        def run(trace):
            composite(
                self.manager,
                self.sbc,
                self.controller,
                delay_s=delay,
                claim_check=claim_check,
                trace=trace,
            )
            return True

        return self._outcome(action, run)

    def _outcome(self, action: str, run, wait: Optional[OutletWait] = None):
        """``run(trace)`` as a PowerOutcome. An error that isn't of the
        power operation (a database that can't be read, say) propagates."""
        trace = self.trace = PowerTrace()
        error = cause = None
        try:
            ok = run(trace)
            if not ok:
                step = trace.stage if trace.stage != "check" else "power_on"
                error = f"{step} failed on {self.sbc.name!r}"
        except (runtime.ActuationError, RuntimeError, ValueError) as e:
            if isinstance(e, ValueError) and trace.stage != "check":
                raise  # not about the delay
            ok, cause = False, e
            error = str(e)
        outcome = PowerOutcome(
            action=action,
            board=self.sbc.name,
            ok=bool(ok),
            switched=trace.switched,
            state=trace.state,
            boards=trace.boards or [self.sbc.name],
            stage=None if ok else trace.stage,
            error=error,
            wait=wait or OutletWait(),
            cause=cause,
        )
        if not ok:
            self._explain(outcome)
        return outcome

    @staticmethod
    def _explain(outcome: PowerOutcome) -> None:
        """Fill in ``code``, and what belongs to it."""
        cause = outcome.cause
        if cause is None:
            outcome.code = NOT_DONE
        elif isinstance(cause, runtime.PowerLeftOffError):
            outcome.code, outcome.reason = LEFT_OFF, cause.reason
            outcome.switched, outcome.state = True, cause.state
            outcome.boards = cause.boards or outcome.boards
        elif isinstance(cause, runtime.ClaimLostDuringWait):
            outcome.code, outcome.refusal = CLAIM_LOST, cause.refusal
        elif isinstance(cause, runtime.OutletBusyError):
            outcome.code = BUSY
        elif isinstance(cause, PowerOutcomeUnknownError):
            outcome.code = UNCONFIRMED
        elif not outcome.switched and isinstance(
            cause, (runtime.ActuationError, ValueError)
        ):
            outcome.code = REFUSED
        else:
            outcome.code = FAILED


def reboot_left_out(
    manager: ResourceManager,
    sbc: SBC,
    action: str,
    reason: str,
    off_at: Optional[datetime],
) -> PowerOutcome:
    """The outcome of the ``action`` (``power_cycle`` or ``power_on``) that
    a card write leaves out because its caller lost the board while it was
    off for the write (#143); recorded as such."""
    cause = runtime.left_off_before_reboot(manager, sbc, action, reason, off_at)
    return PowerOutcome(
        action=action,
        board=sbc.name,
        ok=False,
        switched=True,
        state=cause.state,
        boards=cause.boards or [sbc.name],
        stage="check",
        error=str(cause),
        code=LEFT_OFF,
        reason=cause.reason,
        cause=cause,
    )
