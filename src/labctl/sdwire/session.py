"""One operation on a board's SD card, from the claim to the hand-back
(#129, D034).

A :class:`CardSession` owns the sequence every SD card command goes
through, which the CLI and the MCP server used to carry a copy of each:
keep the caller's claim alive, check the board is off, switch the card to
the host, wait for it, run the operation, switch the card back, and stop
the keepalive. It returns a :class:`CardResult`, which says what failed,
at which step, and where the card is now; the front ends only word it.

    with CardSession(ctrl, sbc, keepalive=start_keepalive) as card:
        result = card.read(lambda: ctrl.list_files(1))
        ...  # word the result; the claim is still renewed here

Mounting, unmounting, flushing and stopping a writer stay in the
controller and :mod:`labctl.sdwire.writer`; how they ended comes back
typed, as a :class:`~labctl.sdwire.writer.CardOutcome`. How processes are
kept off each other's cards isn't the session's business either (#129
leaves that open).
"""

from __future__ import annotations

import enum
from dataclasses import dataclass
from typing import Any, Callable, Optional

from labctl.sdwire import power_guard
from labctl.sdwire.power_guard import BoardOffCheck
from labctl.sdwire.writer import CardOutcome, CardWriteError


class Stage(enum.Enum):
    """The step a card operation is at, or failed in."""

    SWITCH = "switch"  # to the host, and the wait for the card there
    USE = "use"  # the read itself
    RESTORE = "restore"  # back to the board


class CardFate(enum.Enum):
    """Where the operation left the card."""

    #: The operation didn't move it: refused, or read where it was.
    NOT_SWITCHED = "not_switched"
    #: Switched back to the board.
    RETURNED = "returned"
    #: Left on the host on purpose: it may still be written or mounted.
    KEPT = "kept"
    #: Switching it back failed (``restore_error``): it is on the host.
    STUCK = "stuck"
    #: The switch to the host broke off, and so did the one back: it may be
    #: on either side.
    UNKNOWN = "unknown"


@dataclass
class CardResult:
    """How a card operation ended."""

    value: Any = None
    #: What went wrong, and the step it went wrong in.
    error: Optional[Exception] = None
    stage: Optional[Stage] = None
    fate: CardFate = CardFate.NOT_SWITCHED
    #: Why the card couldn't be switched back.
    restore_error: Optional[Exception] = None
    #: The board isn't known to be off, so nothing was done.
    refusal: Optional[BoardOffCheck] = None

    @property
    def outcome(self) -> Optional[CardOutcome]:
        """What became of the write or flush that failed, if one did."""
        return self.error.outcome if isinstance(self.error, CardWriteError) else None

    @property
    def switch_failed(self) -> bool:
        """The SDWire itself failed (an OSError, such as a USB device that
        dropped off), not the read (#89)."""
        return self.stage is Stage.SWITCH and isinstance(self.error, OSError)

    def switch_failure_text(self) -> str:
        """What ``switch_failed`` means for the caller, card included."""
        text = f"SDWire switch failed: {self.error}"
        if self.restore_error is None:
            return text
        where = "may be" if self.fate is CardFate.UNKNOWN else "is still"
        return (
            f"{text}; switching the card back to the board failed too "
            f"({self.restore_error}): it {where} on the host"
        )


class CardSession:
    """One operation on ``sbc``'s card through ``ctrl``, an
    ``SDWireController``. ``keepalive`` starts the renewal of the caller's
    claim and returns it; it is stopped when the session closes, unless it
    was handed over (:meth:`hand_over_keepalive`)."""

    def __init__(self, ctrl, sbc, *, keepalive: Optional[Callable[[], Any]] = None):
        self.ctrl = ctrl
        self.sbc = sbc
        self._start_keepalive = keepalive
        self.keepalive: Any = None

    def __enter__(self) -> "CardSession":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def close(self) -> None:
        keepalive = self.hand_over_keepalive()
        if keepalive is not None:
            keepalive.stop()

    def hand_over_keepalive(self) -> Any:
        """Someone else stops it: the claim is renewed past the session,
        until a writer that couldn't be confirmed stopped has exited."""
        keepalive, self.keepalive = self.keepalive, None
        return keepalive

    def _keep_claim(self) -> None:
        if self._start_keepalive is not None and self.keepalive is None:
            self.keepalive = self._start_keepalive()

    # -- reading -------------------------------------------------------------

    def read(
        self,
        use: Callable[[], Any],
        *,
        force: bool = False,
        not_ready: Callable[[], None] = lambda: None,
    ) -> CardResult:
        """``use()`` with the card on the host.

        A card already there is read in place and left there. Otherwise it
        is switched to the host and back, only when the board is confirmed
        off or with ``force`` (:func:`power_guard.read_access`).
        ``not_ready`` is called when the card doesn't show up in time; the
        read is tried all the same, because without the ``sudo dd`` rule
        the probe can miss a card that reads fine (#79 review 8).

        Any exception of ``use`` is the result's ``error``. An interrupt
        goes on to the caller once the card is back on the board, unless it
        cut an unmount short: that is an ``error`` too.
        """
        needs_switch, refusal = power_guard.read_access(
            self.sbc, self.ctrl, force=force
        )
        if refusal is not None:
            return CardResult(refusal=refusal)
        self._keep_claim()
        result = CardResult()
        moved = False  # the card is on the host
        half_moved = False  # the switch there broke off
        try:
            result.stage = Stage.SWITCH
            if needs_switch:
                try:
                    self.ctrl.switch_to_host()
                except OSError:
                    # A USB error: the mux may have moved all the same. The
                    # board's side is where the card was, so put it there.
                    half_moved = True
                    raise
                moved = True
                if self.ctrl.wait_for_host() is None:
                    not_ready()
            result.stage = Stage.USE
            result.value = use()
            result.stage = None
        except Exception as e:
            result.error = e
        except BaseException as e:
            # Ctrl-C during the bounded umount: what became of it is what
            # the caller has to hear (#71).
            cut_short = getattr(e, "card_write_error", None)
            if cut_short is None:
                if moved:
                    self._restore(result)
                raise
            result.error = cut_short
        outcome = result.outcome
        if outcome is not None and not outcome.refused:
            # Its partition may still be mounted, or the umount still be
            # running: never switch the card then.
            result.fate = CardFate.KEPT
        elif moved or half_moved:
            self._restore(result)
            if half_moved and result.fate is CardFate.STUCK:
                result.fate = CardFate.UNKNOWN
        return result

    def _restore(self, result: CardResult) -> None:
        """Switch the card back to the board. A USBError from the sdwire
        library (an OSError) is a failed restore like a RuntimeError, so
        the caller hears that the card is still on the host (#79 review 8)."""
        try:
            self.ctrl.switch_to_dut()
        except (RuntimeError, OSError) as e:
            result.fate, result.restore_error = CardFate.STUCK, e
        else:
            result.fate = CardFate.RETURNED
