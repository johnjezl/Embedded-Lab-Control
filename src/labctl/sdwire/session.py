"""One operation on a board's SD card, from the claim to the hand-back
(#129, D034).

A :class:`CardSession` owns the sequence every SD card command goes
through, which the CLI and the MCP server used to carry a copy of each:
keep the caller's claim alive, check the board is off (a write switches it
off), switch the card to the host, wait for it, run the operation, switch
the card back, and stop the keepalive. It returns a :class:`CardResult`,
which says what failed, at which step, and where the card is now; the
front ends only word it.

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
import time
from dataclasses import dataclass, field
from typing import Any, Callable, ContextManager, Optional

from labctl.sdwire import power_guard
from labctl.sdwire import writer as card_writer
from labctl.sdwire.power_guard import BoardOffCheck
from labctl.sdwire.writer import CardOutcome, CardWriteError

#: For the block device and its partitions to appear after a switch to the
#: host, or after the partition table was read again.
SETTLE_SECONDS = 2


class Stage(enum.Enum):
    """The step a card operation is at, or failed in."""

    CHECK = "check"  # a write: is the card free?
    POWER_OFF = "power_off"  # a write: the board
    SWITCH = "switch"  # to the host, and the wait for the card there
    USE = "use"  # the read or write itself
    RESTORE = "restore"  # back to the board
    # Within a flash (USE), for its progress only
    FLASH = "flash"
    FLASHED = "flashed"
    REREAD = "reread"
    COPY = "copy"
    COPIED = "copied"


class CardFate(enum.Enum):
    """Where the operation left the card."""

    #: The operation didn't move it: refused, or read where it was.
    NOT_SWITCHED = "not_switched"
    #: Switched back to the board.
    RETURNED = "returned"
    #: Not switched back, on purpose: it may still be written or mounted,
    #: or holds half an image. (Also when a write couldn't switch it.)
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


class BlockDeviceMissing(RuntimeError):
    """The card didn't show up on the host after the switch."""


@dataclass
class FlashReport:
    """What :meth:`CardSession.flash` wrote."""

    #: SDWireController.flash_image's result.
    image: dict
    #: The partition table was read again, for the copies.
    reread: bool = False
    #: The files copied onto the boot partition afterwards.
    copied: list[str] = field(default_factory=list)
    #: Why they couldn't be, when that doesn't fail the flash.
    copy_error: Optional[RuntimeError] = None


def _no_step(stage: Stage, detail: Any = None) -> None:
    pass


class CardSession:
    """One operation on ``sbc``'s card through ``ctrl``, an
    ``SDWireController``. ``keepalive`` starts the renewal of the caller's
    claim and returns it; it is stopped when the session closes, unless it
    was handed over (:meth:`hand_over_keepalive`).

    ``interrupts`` is for a front end that reports a KeyboardInterrupt (the
    CLI): one that stopped a writer or cut an unmount short comes back as
    the result's ``error``, which says what became of it. It is a context
    manager held around each write, to turn other signals into one. Without
    it an interrupt always goes on to the caller: it is meant for the
    process (the MCP server), not for the operation.

    ``before_switch(stage)`` is called right before a read's card is
    switched, to the host (SWITCH) or back (RESTORE); a RuntimeError from
    it leaves the card where it is, and is reported as a failed switch."""

    def __init__(
        self,
        ctrl,
        sbc,
        *,
        keepalive: Optional[Callable[[], Any]] = None,
        interrupts: Optional[Callable[[], ContextManager]] = None,
        before_switch: Callable[[Stage], None] = lambda stage: None,
    ):
        self.ctrl = ctrl
        self.sbc = sbc
        self._start_keepalive = keepalive
        self._interrupts = interrupts
        self._before_switch = before_switch
        self.keepalive: Any = None
        #: Whether a write that fails from now on gives the card back to the
        #: board. Never one that may still be written or mounted.
        self.hand_back_on_error = False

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
        goes on to the caller once the card is back on the board. One that
        cut an unmount short leaves the card on the host, and is an
        ``error`` too when the front end reports those (``interrupts``).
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
                self._before_switch(Stage.SWITCH)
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
            if cut_short is None or self._interrupts is None:
                # Never a card that may still be mounted (below). While it
                # is waited for nothing is: a probe was cut short then.
                mounted = result.stage is Stage.USE and not (
                    cut_short is None or cut_short.outcome.refused
                )
                if moved and not mounted:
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

    # -- writing -------------------------------------------------------------

    def write(
        self,
        put: Callable[[], Any],
        *,
        manager,
        no_plug_ok: bool = False,
        catching: type[Exception] = RuntimeError,
        on_step: Callable[..., None] = _no_step,
    ) -> CardResult:
        """``put()`` with the board switched off and its card on the host;
        then the card goes back, and the board stays off.

        Nothing is changed when the card is busy (stage CHECK), nor
        written when the board can't be switched off (POWER_OFF). After an
        error the card stays on the host, unless ``hand_back_on_error`` is
        set by then; it always stays while it may still be written or
        mounted (#71). An exception other than ``catching`` goes on to the
        caller with the card where it is.

        ``on_step(stage)`` is called as each step begins, for RESTORE with
        what ``put`` returned.
        """
        self._keep_claim()
        result = CardResult(stage=Stage.CHECK)
        try:
            power_guard.refuse_busy_card(self.ctrl)  # before the power-off
            result.stage = Stage.POWER_OFF
            on_step(result.stage)
            # The card must not leave a running board (bus contention).
            power_guard.power_off_before_host_switch(
                manager, self.sbc, no_plug_ok=no_plug_ok
            )
        except RuntimeError as e:
            result.error = e
            return result
        try:
            result.stage = Stage.SWITCH
            on_step(result.stage)
            self.ctrl.switch_to_host()
            time.sleep(SETTLE_SECONDS)
            result.stage = Stage.USE
            on_step(result.stage)
            result.value = put()
            result.stage = Stage.RESTORE
            on_step(result.stage, result.value)
            self.ctrl.switch_to_dut()
            result.stage, result.fate = None, CardFate.RETURNED
        except catching as e:
            result.error = e
            if result.outcome is None and self.hand_back_on_error:
                self._restore(result, catching=Exception)
            elif result.outcome is None and result.stage is Stage.RESTORE:
                result.fate, result.restore_error = CardFate.STUCK, e
            else:
                result.fate = CardFate.KEPT
        return result

    def _interruptible(self, put: Callable[[], Any]) -> Any:
        """``put()``, a write. An interrupt has stopped the writer first:
        what became of it is then raised in its place (#71)."""
        if self._interrupts is None:
            return put()
        try:
            with self._interrupts():
                return put()
        except KeyboardInterrupt as e:
            if getattr(e, "card_write_error", None) is None:
                raise
            raise e.card_write_error from e

    def update(self, partition: int, file_pairs: list, *, manager, **options):
        """Copy, rename and delete files on a partition
        (``SDWireController.update_files``); its result is the ``value``.
        ``options`` are update_files's and :meth:`write`'s."""
        files = {
            name: options.pop(name)
            for name in ("renames", "deletes", "source_names")
            if name in options
        }
        return self.write(
            lambda: self._interruptible(
                lambda: self.ctrl.update_files(partition, file_pairs, **files)
            ),
            manager=manager,
            **options,
        )

    def flash(
        self,
        image_path: str,
        *,
        manager,
        no_plug_ok: bool = False,
        copies: Optional[list] = None,
        copy_names: Optional[list[str]] = None,
        copy_error_fails: bool = True,
        on_step: Callable[..., None] = _no_step,
        **image_options,
    ) -> CardResult:
        """Write an image to the card (``SDWireController.flash_image``,
        with ``image_options``), then ``copies`` to its boot partition,
        partition 1 (None: don't even read the partition table again).
        The ``value`` is a :class:`FlashReport`.

        A failed image write leaves the card on the host. Once the image is
        written the card goes back to the board, whether or not the copies
        fail; with ``copy_error_fails`` False a failed copy is only
        reported.
        """

        def put() -> FlashReport:
            block_dev = self.ctrl.get_block_device(settle_time=2)
            if not block_dev:
                block_dev = self.ctrl.get_block_device(settle_time=5)
            if not block_dev:
                raise BlockDeviceMissing("Block device not found")
            on_step(Stage.FLASH, block_dev)
            report = FlashReport(
                self._interruptible(
                    # includes the safety checks of the card and the image
                    lambda: self.ctrl.flash_image(image_path, **image_options)
                )
            )
            self.hand_back_on_error = True
            on_step(Stage.FLASHED, report.image)
            if copies is not None:
                try:
                    self._reread_partitions(block_dev, on_step)
                    report.reread = True
                    if copies:
                        report.copied = self._copy_after_flash(
                            copies, copy_names, on_step
                        )
                except CardWriteError:
                    # umount or sync cut short: the card may still be
                    # written, or mounted; it isn't switched.
                    raise
                except RuntimeError as e:
                    if copy_error_fails:
                        raise
                    report.copy_error = e
            return report

        return self.write(put, manager=manager, no_plug_ok=no_plug_ok, on_step=on_step)

    def _reread_partitions(self, block_dev, on_step) -> None:
        on_step(Stage.REREAD)
        # Bounded without SIGKILL to sudo (#71); its exit status is not
        # checked (a failed re-read shows up in the copies).
        card_writer.run_root_bounded(
            ["sudo", "-n", "partprobe", block_dev],
            timeout=30,
            what=f"partprobe of {block_dev}",
            busy_keys=(block_dev,),
        )
        time.sleep(SETTLE_SECONDS)

    def _copy_after_flash(self, copies, names, on_step) -> list[str]:
        on_step(Stage.COPY)
        options = {} if names is None else {"source_names": names}
        result = self._interruptible(
            lambda: self.ctrl.update_files(1, copies, **options)
        )
        on_step(Stage.COPIED, result["copied"])
        return result["copied"]

    def _restore(self, result: CardResult, catching=(RuntimeError, OSError)) -> None:
        """Switch the card back to the board. A USBError from the sdwire
        library (an OSError) is a failed restore like a RuntimeError, so
        the caller hears that the card is still on the host (#79 review 8)."""
        try:
            self._before_switch(Stage.RESTORE)
            self.ctrl.switch_to_dut()
        except catching as e:
            result.fate, result.restore_error = CardFate.STUCK, e
        else:
            result.fate = CardFate.RETURNED
