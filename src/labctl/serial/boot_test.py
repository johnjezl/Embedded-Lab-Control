"""
Automated boot reliability testing.

Deploys a kernel image, reboots the SBC multiple times, and captures
boot output to determine success rate.
"""

import json
import logging
import os
import re
import time
from contextlib import ExitStack, nullcontext
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, ContextManager, Iterable, Optional

from labctl.core import timeutil
from labctl.serial.capture import capture_serial_output
from labctl.serial.console import ConsoleInUseError, close_console, open_console

if TYPE_CHECKING:
    from labctl.core.audit import Target

logger = logging.getLogger(__name__)


def _write_run_file(path: Path | str, text: str, dir_fd: Optional[int] = None) -> None:
    """Write one run's output without following a planted link.

    The output directory may be shared (e.g. group-writable
    /var/lib/labctl/output), and the content is console output the DUT
    controls. A symlink planted at ``run_NN.txt`` would otherwise redirect
    the write to any file the service user can write, so open with
    O_NOFOLLOW (fails with ELOOP on a symlink), and refuse a file with
    other hard links. Anything that isn't a regular file (e.g. a planted
    FIFO, which would otherwise block the open forever while the caller
    holds the hardware lock) is refused without blocking. With ``dir_fd``
    (a checked directory handle) the file is created relative to it, so the
    directory path itself can't be swapped either. Raises OSError on
    refusal.
    """
    fd = _open_run_file(path, dir_fd)
    try:
        with os.fdopen(fd, "w", closefd=False) as f:
            f.write(text)
    finally:
        os.close(fd)


# With an output directory, one JSON line per run is added to this file in
# it: the test's record, also when labctl dies before its result is read.
RESULTS_FILE = "results.jsonl"


def _append_result(path: Path | str, line: dict, dir_fd: Optional[int]) -> None:
    fd = _open_run_file(path, dir_fd, append=True)
    try:
        with os.fdopen(fd, "w", closefd=False) as f:
            f.write(json.dumps(line) + "\n")
    finally:
        os.close(fd)


def _open_run_file(
    path: Path | str, dir_fd: Optional[int] = None, append: bool = False
) -> int:
    """The emptied run file, opened as :func:`_write_run_file` says; with
    ``append`` not emptied, and written at its end."""
    from labctl.core.safe_open import open_regular_nonblocking

    flags = os.O_WRONLY | os.O_CREAT | (os.O_APPEND if append else 0)
    fd = open_regular_nonblocking(str(path), flags, 0o644, dir_fd=dir_fd)
    try:
        if os.fstat(fd).st_nlink > 1:
            raise OSError(f"refusing to write {path}: it has other hard links")
        if not append:
            os.ftruncate(fd, 0)
    except BaseException:
        os.close(fd)
        raise
    return fd


class _LiveRunFile:
    """Writes a run's console output to its file as it comes (#133), so it
    can be followed, and is there if labctl dies in mid-run. When the run
    ends its file is written once more, as :func:`_run_file_text` has it."""

    def __init__(self, path: Path | str, dir_fd: Optional[int] = None):
        self._fd = _open_run_file(path, dir_fd)

    def feed(self, data: bytes) -> None:
        view = memoryview(data)
        try:
            while view:
                view = view[os.write(self._fd, view) :]
        except OSError as e:  # the write at the end of the run reports it
            logger.debug("Writing a run file failed: %s", e)

    def lost(self, at: Any) -> None:
        pass

    back = lost

    def close(self) -> None:
        os.close(self._fd)


class OffTime:
    """The ``sleep_fn`` of a boot test's power cycles
    (``power_cycle_with_bindings``): it sleeps through the off-time and
    then marks the start of the boot, so that output from before, such as
    the old system's prompt, can't pass the run (#133)."""

    def __init__(self) -> None:
        self._then: Optional[Callable[[], None]] = None
        self._switched_off = False
        #: The cycle's PowerController, to read a power-off that failed.
        self.controller: Any = None

    def arm(self, then: Callable[[], None]) -> None:
        self._then = then
        self._switched_off = False

    def may_be_off(self, error: BaseException) -> bool:
        """Whether the power cycle that failed with ``error`` may have left
        the board off: the power-off was done, or its outcome is unknown.
        Not if a relay check refused it before, or if the power-off failed
        and the outlet reads on."""
        from labctl.power.base import PowerOffFailedError, PowerOutcomeUnknownError

        errors = (error, error.__cause__)
        if self._switched_off or any(
            isinstance(e, PowerOutcomeUnknownError) for e in errors
        ):
            return True
        return any(isinstance(e, PowerOffFailedError) for e in errors) and (
            not self._reads_on()
        )

    def _reads_on(self) -> bool:
        from labctl.power.base import PowerState

        if self.controller is None:
            return False
        try:
            return self.controller.get_state() is PowerState.ON
        except Exception as e:
            logger.warning("Reading the outlet after a failed power-off failed: %s", e)
            return False

    def __call__(self, seconds: float) -> None:
        self._switched_off = True
        time.sleep(seconds)
        self.over()

    def over(self) -> None:
        """The boot starts here, unless it was already marked."""
        then, self._then = self._then, None
        if then is not None:
            then()


@dataclass
class BootRunResult:
    """Result of a single boot run."""

    run_number: int
    passed: bool
    elapsed_seconds: float
    pattern_matched: bool
    output: str = ""
    last_line: str = ""
    error: str = ""
    # The power cycle itself failed (``error`` says how): the board may be
    # off, unlike after a boot that didn't reach the pattern.
    cycle_failed: bool = False
    # The run was refused before its power cycle.
    not_cycled: bool = False
    # It failed with the board switched off, or possibly so.
    board_may_be_off: bool = False
    # The next run is to switch the board on again, whatever else is asked
    # for meanwhile: not after FAILED_CYCLES in a row that left it off.
    owes_power_on: bool = False
    # Times the console connection was lost during the run (and made
    # again): output may be missing.
    console_gaps: int = 0
    # From before the power-off to the end of the capture.
    started_at: Optional[datetime] = None
    ended_at: Optional[datetime] = None

    def to_dict(self) -> dict:
        """The run without its console output."""
        return {
            "run": self.run_number,
            "passed": self.passed,
            "elapsed_seconds": self.elapsed_seconds,
            "started_at": timeutil.iso(self.started_at),
            "ended_at": timeutil.iso(self.ended_at),
            "last_line": _CONTROLS.sub("", self.last_line),
            "error": self.error,
            "cycle_failed": self.cycle_failed,
            "board_may_be_off": self.board_may_be_off,
            "console_gaps": self.console_gaps,
        }

    def output_tail(self) -> str:
        """The end of the console output: at most TAIL_LINES lines and
        TAIL_CHARS characters, without terminal control sequences (a
        firmware menu's clear-screen would wipe the result it is quoted
        in). The run's output file keeps them."""
        text = _CONTROLS.sub("", self.output.replace("\r\n", "\n"))
        tail = "\n".join(text.rstrip().split("\n")[-TAIL_LINES:])
        return tail[-TAIL_CHARS:]


# Terminal sequences: CSI (ESC [ ...), OSC (ESC ] ... BEL or ESC \\), other
# ESC sequences; then any control character left but newline and tab.
_CONTROLS = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]"
    r"|\x1b\][^\x07\x1b\n]*(?:\x07|\x1b\\)"
    r"|\x1b[ -/]*[0-Z\\^-~]"
    r"|[\x00-\x08\x0b-\x1f\x7f-\x9f]"
)
# How much of a failed run's console output the result of a test stopped by
# stop_on_failure quotes.
TAIL_LINES = 40
TAIL_CHARS = 4096


def _run_file_text(result: BootRunResult, total_runs: int, timeout: float) -> str:
    """What a run's output file holds: its console output, or for a run
    without any (nothing, or only blank lines) a note saying so and how the
    run ended, so that every run has a file and a silent boot can't be
    taken for a missing one. The note names labctl as its author: it must
    not read as something the board printed."""
    if result.output.strip():
        return result.output
    source = "no text came from the board"
    if result.console_gaps:
        source = "the console connection was lost for a while, so text may be missing"
    if result.error:
        # E.g. the console couldn't be opened
        source = "if the board printed anything, it was lost"
        end = f"Timed out: no. The run failed: {result.error}"
    elif result.pattern_matched:
        end = f"Timed out: no. The pattern matched after {result.elapsed_seconds:.1f}s."
    elif result.elapsed_seconds >= round(timeout, 1):  # elapsed is rounded too
        end = f"Timed out: yes, after {timeout:g}s."
    else:
        end = (
            "Timed out: no. The console connection closed after "
            f"{result.elapsed_seconds:.1f}s."
        )
    return (
        f"[labctl boot_test: NO CONSOLE OUTPUT CAPTURED in run {result.run_number} "
        f"of {total_runs}]\n"
        f"[This note was written by labctl; {source}.]\n"
        f"[{end}]\n"
    )


@dataclass
class BootTestResult:
    """Result of a complete boot test."""

    sbc_name: str
    expect_pattern: str
    total_runs: int
    timeout_per_run: float
    image: Optional[str] = None
    dest: Optional[str] = None
    partition: Optional[int] = None
    runs: list[BootRunResult] = field(default_factory=list)
    # Per-run output files that couldn't be written (name: reason); the boot
    # results still stand, but the caller must be told the logs are missing.
    output_errors: list[str] = field(default_factory=list)
    # Why the test stopped before all its runs (e.g. the caller's claim
    # on the board was lost), or None when every run was made.
    stopped_reason: Optional[str] = None
    # stop_on_failure ended the test at a failed run, with runs left to make
    # (#128). An outcome the caller asked for, unlike stopped_reason.
    stopped_early: bool = False
    stop_on_failure: bool = False
    # Found right after the failed run that stop_on_failure ended the test
    # at: why the test would have had to stop anyway (the claim was lost).
    # The failure may then be someone else's doing.
    claim_problem: Optional[str] = None
    # The deploy ran (it leaves the board powered off until the first run).
    deployed: bool = False

    @property
    def passed_count(self) -> int:
        return sum(1 for r in self.runs if r.passed)

    @property
    def failed_count(self) -> int:
        return sum(1 for r in self.runs if not r.passed)

    @property
    def pass_rate(self) -> float:
        if not self.runs:
            return 0.0
        return self.passed_count / len(self.runs) * 100

    @property
    def avg_boot_time(self) -> float:
        passed = [r.elapsed_seconds for r in self.runs if r.passed]
        if not passed:
            return 0.0
        return sum(passed) / len(passed)

    def format_summary(self) -> str:
        """Format as human-readable summary."""
        lines = [
            f"Boot Test Results: {self.sbc_name}",
            "=" * 40,
        ]

        if self.image:
            lines.append(
                f"Image: {self.image} -> {self.dest} (partition {self.partition})"
            )
        else:
            lines.append("Image: (no deploy, testing current SD contents)")

        lines.append(f"Pattern: '{self.expect_pattern}'")
        lines.append(f"Timeout: {self.timeout_per_run:.0f}s per boot")
        lines.append("")

        for r in self.runs:
            status = "PASS" if r.passed else "FAIL"
            detail = "pattern matched" if r.pattern_matched else ""
            if not r.passed:
                if r.error:
                    detail = r.error
                elif r.last_line:
                    detail = f'timeout, last output: "{r.last_line}"'
                else:
                    detail = "timeout, no output"
            if r.console_gaps:
                detail += (
                    f" (console connection lost {r.console_gaps} time(s): "
                    "output may be missing)"
                )
            lines.append(
                f"Run {r.run_number:2d}/{self.total_runs}: "
                f"{status} ({r.elapsed_seconds:.1f}s) - {detail}"
            )

        if self.stopped_reason:
            lines.append(
                f"STOPPED after {len(self.runs)} of {self.total_runs} runs: "
                f"{self.stopped_reason}"
            )

        if self.deployed and not self.runs:
            lines.append(
                f"{self.sbc_name} was powered off for the deploy and is left off."
            )

        if self.stop_on_failure and self.runs and not self.runs[-1].passed:
            lines.extend(self._failed_run_lines())
        elif self.runs and self.runs[-1].board_may_be_off:
            lines.append(
                f"The last power cycle failed: {self.sbc_name} may be switched off."
            )

        lines.append("")
        if self.stopped_reason and not self.runs:
            lines.append("Result: STOPPED before the first run (no boots tested)")
        elif self.stopped_reason or self.stopped_early:
            lines.append(
                f"Result: INCOMPLETE, {self.passed_count}/{len(self.runs)} "
                f"boots successful ({self.pass_rate:.0f}%) in "
                f"{len(self.runs)} of {self.total_runs} runs"
            )
        else:
            lines.append(
                f"Result: {self.passed_count}/{len(self.runs)} boots successful "
                f"({self.pass_rate:.0f}%)"
            )

        if self.passed_count > 0:
            lines.append(f"Average boot time (successful): {self.avg_boot_time:.1f}s")

        # Failure mode breakdown
        if self.failed_count > 0:
            timeout_partial = sum(
                1 for r in self.runs if not r.passed and not r.error and r.last_line
            )
            timeout_none = sum(
                1 for r in self.runs if not r.passed and not r.error and not r.last_line
            )
            errors = sum(1 for r in self.runs if not r.passed and r.error)
            lines.append("Failure modes:")
            if timeout_partial:
                lines.append(f"  - Timeout with partial output: {timeout_partial}")
            if timeout_none:
                lines.append(f"  - Timeout with no output: {timeout_none}")
            if errors:
                lines.append(f"  - Errors: {errors}")

        if self.output_errors:
            lines.append("")
            lines.append(
                f"WARNING: {len(self.output_errors)} run output file(s) "
                "were NOT saved:"
            )
            lines.extend(f"  - {err}" for err in self.output_errors)

        return "\n".join(lines)

    def _failed_run_lines(self) -> list[str]:
        """What a test with stop_on_failure says about the run that failed:
        whether it cut the test short, how the board was left, and the
        run's last output. Also when that was the last run (or the only
        one), so a caller making one call per boot gets it too."""
        failed = self.runs[-1]
        lines = [
            f"stopped_early: {'true' if self.stopped_early else 'false'}",
            f"STOPPED at the first failure (stop_on_failure): "
            f"{len(self.runs)} of {self.total_runs} runs attempted, run "
            f"{failed.run_number} failed.",
        ]
        if failed.cycle_failed:
            lines.append(
                "The power cycle itself failed, so the board may be off: "
                f"{failed.error}"
            )
        else:
            lines.append(
                f"{self.sbc_name} was left as it is: this test took no power "
                "action after the failed run."
            )
        if self.claim_problem:
            lines.append(
                f"WARNING: {self.claim_problem}. The failure, and the "
                "board's state, may be someone else's doing."
            )
        tail = failed.output_tail()
        if tail:
            # Marked line by line: a board can print "Result: ..." too.
            lines.append(f"Last console output of run {failed.run_number}:")
            lines.extend(f"  | {line}" for line in tail.split("\n"))
        else:
            lines.append(f"Run {failed.run_number} has no console output to show.")
        return lines


def _touching(
    fn: Optional[Callable[..., Any]],
    touched: list[Callable[[], None]],
    note: Callable[..., None],
    *kinds: str,
) -> Optional[Callable[..., Any]]:
    """``fn`` (None stays None), calling the boot test's ``touching()``
    (the first item of ``touched`` once it runs) and ``note(*kinds)``, the
    shared hardware ``fn`` touches, before each call."""
    if fn is None:
        return None

    def wrapped(*args: Any, **kwargs: Any) -> Any:
        note(*kinds)
        if touched:
            touched[0]()
        return fn(*args, **kwargs)

    return wrapped


class _Affected:
    """The boards a boot test affected: those sharing, when it touched it,
    the plug outlet or SDWire it was started with (``used``: ``plug``,
    ``sdwire``). A test can take long, and boards may be rewired or
    renamed before it ends; it keeps driving the hardware ``target``'s
    board had at the start (#97). It only reads the console, so a board
    sharing just the serial device isn't affected."""

    def __init__(self, target: "Target"):
        self.target = target
        self.used: set[str] = set()
        self._boards: dict[int, Any] = {}
        self._missed: set[str] = set()

    def note(self, *kinds: str) -> None:
        """The test is about to touch this hardware. Never raises: a lookup
        that fails is made again at the end."""
        self.used.update(kinds)
        self._missed.update(self._look_up(kinds))

    def _look_up(self, kinds: Iterable[str]) -> set[str]:
        """Add the boards sharing ``kinds`` now; the kinds whose lookup
        failed."""
        failed = set()
        for kind in kinds:
            try:
                for board in self._sharing(kind):
                    self._boards[board.id] = board
            except Exception:  # noqa: BLE001 - recording must not break the test
                logger.debug("boards sharing the %s unknown", kind, exc_info=True)
                failed.add(kind)
        return failed

    def _sharing(self, kind: str) -> list:
        from labctl.core.manager import ResourceManager

        sbc = self.target.sbc
        manager = ResourceManager(self.target.db)
        plug = getattr(sbc, "power_plug", None)
        sdwire = getattr(sbc, "sdwire", None)
        if kind == "plug" and plug is not None:
            outlet = (plug.plug_type.value, plug.address, plug.plug_index)
            return self._resolved(manager, plug=outlet)
        if kind == "sdwire" and sdwire is not None:
            return self._resolved(manager, sdwire_device_id=sdwire.id)
        return []

    @staticmethod
    def _resolved(manager: Any, **hardware: Any) -> list:
        """Every board on ``hardware``: looked up again when one was renamed
        or deleted between its name being read and the board."""
        for _ in range(5):
            names = manager.sbcs_sharing_hardware(**hardware)
            boards = [manager.get_sbc_by_name(name) for name in names]
            if None not in boards:
                return boards
        raise LookupError("the boards keep changing")

    def boards(self) -> list:
        self._look_up(self._missed)
        return sorted(self._boards.values(), key=lambda b: b.name)


def run_boot_test(
    sbc_name: str,
    expect_pattern: str,
    tcp_host: str,
    tcp_port: int,
    power_cycle_fn,
    runs: int = 10,
    timeout: float = 30.0,
    deploy_fn=None,
    image: str | None = None,
    dest: str | None = None,
    partition: int = 1,
    output_dir: str | None = None,
    output_dir_fd: Optional[int] = None,
    progress_fn=None,
    before_run_fn=None,
    *,
    stop_on_failure: bool = False,
    off_time: Optional[OffTime] = None,
    hardware: Callable[[], ContextManager] = nullcontext,
    claim_check_fn=None,
    test_id: Optional[str] = None,
    target=None,
) -> BootTestResult:
    """:func:`_run_boot_test`, recorded as ``boot_test`` against
    ``target`` (an audit.Target for the SBC) when given: one event for
    the test, with its counts, and ``error`` if it stopped before all its
    runs (failed boots are an outcome, in the counts, and so is a stop at
    one that ``stop_on_failure`` asked for: ``stopped_early``). Its power cycles,
    deploy and card switches are recorded by the code that does them.
    The boards sharing hardware it touched are affected too and get the
    event with ``via=<sbc>`` (:meth:`Target.run_shared`): those on the
    plug outlet once it power-cycles, those on the SDWire once it deploys
    (which also switches the board off, so the outlet's too). Every event
    says which it touched, for custody (``touched``, #97)."""
    if target is not None:
        touched = []
        affected = _Affected(target)
        power_cycle_fn = _touching(power_cycle_fn, touched, affected.note, "plug")
        deploy_fn = _touching(deploy_fn, touched, affected.note, "plug", "sdwire")
    kwargs = dict(
        sbc_name=sbc_name,
        expect_pattern=expect_pattern,
        tcp_host=tcp_host,
        tcp_port=tcp_port,
        power_cycle_fn=power_cycle_fn,
        runs=runs,
        timeout=timeout,
        deploy_fn=deploy_fn,
        image=image,
        dest=dest,
        partition=partition,
        output_dir=output_dir,
        output_dir_fd=output_dir_fd,
        progress_fn=progress_fn,
        before_run_fn=before_run_fn,
        stop_on_failure=stop_on_failure,
        off_time=off_time,
        hardware=hardware,
        claim_check_fn=claim_check_fn,
        test_id=test_id,
    )
    if target is None:
        return _run_with_console(**kwargs)

    def run(touching: Callable[[], None]) -> BootTestResult:
        touched.append(touching)
        return _run_with_console(**kwargs)

    return target.run_shared(
        "boot_test",
        run,
        target.sharers or affected.boards,
        summary=lambda r: {
            "completed_runs": len(r.runs),
            "passed": r.passed_count,
            "stopped": r.stopped_reason,
            **({"stopped_early": True} if r.stopped_early else {}),
        },
        failed=lambda r: r.stopped_reason is not None,
        late_details=lambda: {"touched": sorted(affected.used)},
        runs=runs,
        image=os.path.basename(image) if image else None,
    )


#: The hardware is kept, and a stop or the server's exit waits, for at most
#: this many failed power cycles in a row; then the board is left off.
FAILED_CYCLES = 3


class HardwareWaitEnded(RuntimeError):
    """Raised by ``hardware()`` instead of waiting on: why the test must
    stop."""


def _run_with_console(**kwargs: Any) -> BootTestResult:
    """:func:`_run_boot_test`, holding the console from before the deploy
    to the end, so no other program can take it in between. When one has
    it already, nothing is started: every run would be refused, and a
    deploy would leave the board off."""
    reader = open_console(kwargs["tcp_host"], kwargs["tcp_port"], must_connect=False)
    try:
        if reader.in_use and not reader.connected:
            untouched = "The board was not power-cycled."
            if kwargs["deploy_fn"]:
                untouched = "Nothing was deployed."
            raise ConsoleInUseError(f"{reader.last_error} {untouched}")
        return _run_boot_test(**kwargs)
    finally:
        close_console(reader)


def _run_boot_test(
    sbc_name: str,
    expect_pattern: str,
    tcp_host: str,
    tcp_port: int,
    power_cycle_fn,
    runs: int = 10,
    timeout: float = 30.0,
    deploy_fn=None,
    image: str | None = None,
    dest: str | None = None,
    partition: int = 1,
    output_dir: str | None = None,
    output_dir_fd: Optional[int] = None,
    progress_fn=None,
    before_run_fn=None,
    stop_on_failure: bool = False,
    off_time: Optional[OffTime] = None,
    hardware: Callable[[], ContextManager] = nullcontext,
    claim_check_fn=None,
    test_id: Optional[str] = None,
) -> BootTestResult:
    """Run automated boot reliability test.

    Args:
        sbc_name: Name of the SBC being tested
        expect_pattern: Regex to match for "success"
        tcp_host: Host where ser2net is running
        tcp_port: TCP port for serial console
        power_cycle_fn: Callable that power cycles the SBC (off, wait, on)
        runs: Number of boot cycles
        timeout: Seconds to wait per boot for pattern match
        deploy_fn: Optional callable to deploy image before testing
        image: Image filename (for reporting)
        dest: Destination filename (for reporting)
        partition: Partition number (for reporting)
        output_dir: Save per-run output here, one ``run_NN.txt`` per run
            made (a run without console output gets a note saying so), and
            add a line per run to RESULTS_FILE there
        output_dir_fd: Optional open handle for ``output_dir`` (already
            checked and created by the caller); files are created
            relative to it and ``output_dir`` is only used for messages
        progress_fn: Optional callback(run_number, total, result) for progress
        before_run_fn: Optional callable run before the deploy and before
            each run's power cycle, inside ``hardware``; it returns None
            to go on, or a reason to stop the test there (recorded as
            ``stopped_reason``). Used to stop when the caller's claim on
            the board is lost mid-test.
        stop_on_failure: End the test at the first failed run: no further
            run starts and the board's power isn't touched again, so an OS
            it fell back to isn't cut off (``stopped_early``, #128)
        off_time: The ``sleep_fn`` that ``power_cycle_fn`` passes to
            power_cycle_with_bindings: a run counts output from the end of
            the off-time on. Without it, from the end of the cycle on.
        hardware: Makes the context manager to hold around the deploy and
            around each power cycle, not while a boot is awaited
        claim_check_fn: Why the caller's claim is no longer good, or None;
            asked after a run that stop_on_failure ends the test at
            (default: before_run_fn)
        test_id: Named in RESULTS_FILE
    """
    result = BootTestResult(
        sbc_name=sbc_name,
        expect_pattern=expect_pattern,
        total_runs=runs,
        timeout_per_run=timeout,
        image=image,
        dest=dest,
        partition=partition,
        stop_on_failure=stop_on_failure,
    )

    # Create output dir if needed (a caller-provided handle already exists).
    # Before the deploy, which powers the board off: a failure here must
    # leave the board as it was.
    if output_dir and output_dir_fd is None:
        os.makedirs(output_dir, exist_ok=True)

    # Deploy if requested
    def must_stop() -> bool:
        reason = before_run_fn() if before_run_fn else None
        if reason:
            logger.warning("Boot test of %s stopped: %s", sbc_name, reason)
            result.stopped_reason = reason
        return bool(reason)

    # Holds the hardware from the deploy, which switches the board off, until
    # the first run has switched it on: another board's long call must not
    # come in between.
    # Also from a power cycle that failed until the next one.
    deploying = ExitStack()
    board_off = False
    failed_cycles = 0  # in a row, with the board (possibly) off

    def take_hardware(held: ExitStack) -> bool:
        try:
            held.enter_context(hardware())
        except HardwareWaitEnded as e:
            logger.warning("Boot test of %s stopped: %s", sbc_name, e)
            result.stopped_reason = str(e)
            return False
        return True

    if deploy_fn:
        with deploying:
            if not take_hardware(deploying):
                return result
            if must_stop():  # e.g. claimed while this waited for its turn
                return result
            deploy_fn()
            deploying = deploying.pop_all()
        result.deployed = board_off = True

    carried = result.deployed
    try:
        for i in range(1, runs + 1):
            name = f"run_{i:02d}.txt"
            live = None
            with deploying.pop_all() as held:  # held.close() lets go of it early
                if not carried and not take_hardware(held):
                    break
                carried = False
                if must_stop():
                    break
                started_at = timeutil.now()
                if output_dir:
                    try:
                        if output_dir_fd is not None:
                            live = _LiveRunFile(name, output_dir_fd)
                        else:
                            live = _LiveRunFile(Path(output_dir) / name)
                    except OSError as e:  # reported by the write after the run
                        logger.debug("No live run file %s: %s", name, e)
                try:
                    run_result = _run_single_boot(
                        run_number=i,
                        tcp_host=tcp_host,
                        tcp_port=tcp_port,
                        power_cycle_fn=power_cycle_fn,
                        expect_pattern=expect_pattern,
                        timeout=timeout,
                        off_time=off_time,
                        live=live,
                        cycle_done=held.close,
                        board_off=board_off,
                    )
                finally:
                    if live is not None:
                        live.close()
                board_off = run_result.board_may_be_off
                failed_cycles = failed_cycles + 1 if board_off else 0
                run_result.owes_power_on = board_off and failed_cycles < FAILED_CYCLES
                if run_result.owes_power_on and i < runs and not stop_on_failure:
                    deploying, carried = held.pop_all(), True
            run_result.started_at, run_result.ended_at = started_at, timeutil.now()

            result.runs.append(run_result)

            # Save per-run output, one file per run
            if output_dir:
                text = _run_file_text(run_result, runs, timeout)
                run_file = Path(output_dir) / name
                try:
                    if output_dir_fd is not None:
                        _write_run_file(name, text, dir_fd=output_dir_fd)
                    else:
                        _write_run_file(run_file, text)
                except OSError as e:
                    logger.warning("Not writing %s: %s", run_file, e)
                    result.output_errors.append(f"{name}: {e.strerror or e}")
                line = {
                    "test_id": test_id,
                    "sbc_name": sbc_name,
                    **run_result.to_dict(),
                }
                try:
                    if output_dir_fd is not None:
                        _append_result(RESULTS_FILE, line, output_dir_fd)
                    else:
                        _append_result(Path(output_dir) / RESULTS_FILE, line, None)
                except OSError as e:
                    logger.warning("Not adding to %s: %s", RESULTS_FILE, e)
                    result.output_errors.append(
                        f"{RESULTS_FILE} (run {i}): {e.strerror or e}"
                    )

            if progress_fn:
                progress_fn(i, runs, run_result)

            if stop_on_failure and not run_result.passed:
                logger.warning("Boot test of %s stopped: run %d failed", sbc_name, i)
                result.stopped_early = i < runs
                check = claim_check_fn or before_run_fn
                if check:
                    result.claim_problem = check()
                break

            if run_result.not_cycled:  # the runs left would be refused as well
                logger.warning(
                    "Boot test of %s stopped: %s", sbc_name, run_result.error
                )
                result.stopped_reason = f"run {i} was refused: {run_result.error}"
                break
    finally:
        deploying.close()

    return result


def _run_single_boot(
    run_number: int,
    tcp_host: str,
    tcp_port: int,
    power_cycle_fn,
    expect_pattern: str,
    timeout: float,
    off_time: Optional[OffTime] = None,
    live: Optional[_LiveRunFile] = None,
    cycle_done: Callable[[], None] = lambda: None,
    board_off: bool = False,
) -> BootRunResult:
    """Execute a single boot cycle and capture output.

    The console is opened before the power-off, so nothing the board prints
    is missed (#133), and what came before the end of the off-time is
    dropped. A console that can't be opened yet isn't an error until the
    board is on: a USB one may come up with it. One that another program
    has open is: the board is then not power-cycled, unless the deploy or a
    failed power cycle left it off (``board_off``): then it is switched on
    all the same.

    ``cycle_done`` is called once the board has been switched on."""
    cycling = cycled = booting = False
    off_time = off_time or OffTime()
    reader = open_console(tcp_host, tcp_port, must_connect=False)
    console = reader.subscribe()

    def boot_starts() -> None:
        nonlocal booting
        booting = True
        if live is not None:
            reader.add(live)
        console.restart()

    try:
        if reader.in_use and not reader.connected and not board_off:
            raise ConsoleInUseError(
                f"{reader.last_error} The board was not power-cycled."
            )
        # Power cycle: off, wait, on
        cycling = True
        off_time.arm(boot_starts)
        try:
            power_cycle_fn()
        except RuntimeError:
            raise
        except Exception as e:  # e.g. the database, between off and on
            logger.exception("Power cycle of run %d failed", run_number)
            raise RuntimeError(f"{type(e).__name__}: {e}") from e
        cycled = True
        off_time.over()
        cycle_done()

        # Boot times count from 1 s after power-on, as they always have
        time.sleep(1)

        # Capture serial output
        capture = capture_serial_output(
            tcp_host=tcp_host,
            tcp_port=tcp_port,
            timeout=timeout,
            until_pattern=expect_pattern,
            console=console,
        )

        # Extract last non-empty line for failure reporting
        last_line = ""
        if capture.output:
            output_lines = capture.output.strip().splitlines()
            if output_lines:
                last_line = output_lines[-1][:80]  # Truncate

        return BootRunResult(
            run_number=run_number,
            passed=capture.pattern_matched,
            elapsed_seconds=capture.elapsed_seconds,
            pattern_matched=capture.pattern_matched,
            output=capture.output,
            last_line=last_line,
            console_gaps=capture.gaps,
        )

    except RuntimeError as e:
        # E.g. a power-on whose outcome is unknown: keep what the board said
        said = (console.recv_within(0) or b"") if booting else b""
        lines = [x.rstrip() for x in said.decode("utf-8", "replace").split("\n")]
        output = "\n".join(lines).rstrip()
        return BootRunResult(
            run_number=run_number,
            passed=False,
            elapsed_seconds=0.0,
            pattern_matched=False,
            output=output,
            last_line=output.split("\n")[-1][:80],
            error=str(e),
            cycle_failed=cycling and not cycled,
            not_cycled=not cycling,
            board_may_be_off=(
                cycling and not cycled and (board_off or off_time.may_be_off(e))
            ),
            console_gaps=console.gaps if booting else 0,
        )
    finally:
        reader.remove(console)
        if live is not None:
            reader.remove(live)
        close_console(reader)
