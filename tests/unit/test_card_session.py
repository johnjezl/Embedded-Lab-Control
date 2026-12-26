"""labctl.sdwire.session: the one SD card sequence behind the CLI and MCP
(#129, D034), and the typed outcome of a write or flush."""

from contextlib import contextmanager, nullcontext
from unittest.mock import MagicMock, patch

import pytest

from labctl.sdwire import writer
from labctl.sdwire.power_guard import NO_PLUG, BoardOffCheck
from labctl.sdwire.session import BlockDeviceMissing, CardFate, CardSession, Stage
from labctl.sdwire.writer import CardOutcome, CardWriteError, Cause, WriterState


@pytest.fixture
def steps():
    """What the session did, in order."""
    return []


@pytest.fixture
def ctrl(steps):
    ctrl = MagicMock()
    ctrl.switch_to_host.side_effect = lambda: steps.append("host")
    ctrl.switch_to_dut.side_effect = lambda: steps.append("dut")
    ctrl.wait_for_host.side_effect = lambda: steps.append("wait") or "/dev/sdz"
    return ctrl


@pytest.fixture
def keepalive(steps):
    """Starts one, as the front ends do."""
    keepalive = MagicMock()
    keepalive.stop.side_effect = lambda: steps.append("claim stop")

    def start():
        steps.append("claim start")
        return keepalive

    return start


@pytest.fixture
def session(ctrl, keepalive):
    """As the CLI makes one: it reports interrupts."""
    return CardSession(ctrl, MagicMock(), keepalive=keepalive, interrupts=nullcontext)


def _interrupt():
    """A Ctrl-C that stopped a writer or an unmount first (#71)."""
    interrupt = KeyboardInterrupt()
    interrupt.card_write_error = CardWriteError(
        "umount interrupted", kind=writer.INTERRUPTED
    )
    return interrupt


def _access(needs_switch=True, refusal=None):
    return patch(
        "labctl.sdwire.power_guard.read_access", return_value=(needs_switch, refusal)
    )


def _failing(error):
    def use():
        raise error

    return use


class TestRead:
    def test_round_trip(self, session, steps):
        with _access(), session as card:
            result = card.read(lambda: steps.append("read") or "data")
            steps.append("worded")
        assert result.value == "data" and result.error is None
        assert result.fate is CardFate.RETURNED
        # The claim is renewed until the caller is done with the result.
        assert steps == [
            "claim start",
            "host",
            "wait",
            "read",
            "dut",
            "worded",
            "claim stop",
        ]

    def test_card_on_the_host_is_read_in_place(self, session, steps):
        with _access(needs_switch=False), session as card:
            result = card.read(lambda: "data")
        assert result.value == "data"
        assert result.fate is CardFate.NOT_SWITCHED
        assert steps == ["claim start", "claim stop"]

    def test_refused_board_does_nothing(self, session, steps):
        check = BoardOffCheck(NO_PLUG)
        with _access(False, check), session as card:
            result = card.read(lambda: steps.append("read"))
        assert result.refusal is check
        assert steps == []

    def test_card_that_never_shows_up_is_read_all_the_same(self, session, ctrl):
        ctrl.wait_for_host.side_effect = lambda: None
        told = []
        with _access(), session as card:
            result = card.read(lambda: "data", not_ready=lambda: told.append(1))
        assert result.value == "data" and told == [1]

    def test_failed_read_hands_the_card_back(self, session):
        error = FileNotFoundError("/x")
        with _access(), session as card:
            result = card.read(_failing(error))
        assert result.error is error and result.stage is Stage.USE
        assert result.fate is CardFate.RETURNED and not result.switch_failed

    @pytest.mark.parametrize("error", [RuntimeError("busy"), OSError(19, "gone")])
    def test_failed_restore(self, session, ctrl, error):
        ctrl.switch_to_dut.side_effect = error
        with _access(), session as card:
            result = card.read(lambda: "data")
        assert result.value == "data"
        assert result.fate is CardFate.STUCK and result.restore_error is error

    def test_cut_short_umount_keeps_the_card(self, session, steps):
        error = CardWriteError("umount stopped", kind=writer.TIMED_OUT)
        with _access(), session as card:
            result = card.read(_failing(error))
        assert result.fate is CardFate.KEPT and result.outcome is error.outcome
        assert "dut" not in steps

    def test_refusal_by_another_write_hands_the_card_back(self, session, steps):
        with _access(), session as card:
            result = card.read(_failing(writer.CardBusyError("dd is running")))
        assert result.outcome.refused and result.fate is CardFate.RETURNED

    def test_refused_switch_is_not_undone(self, session, ctrl, steps):
        ctrl.switch_to_host.side_effect = writer.CardBusyError("dd is running")
        with _access(), session as card:
            result = card.read(lambda: "data")
        assert result.stage is Stage.SWITCH and not result.switch_failed
        assert result.fate is CardFate.NOT_SWITCHED and "dut" not in steps

    def test_broken_off_switch_is_undone(self, session, ctrl, steps):
        """The USB device drops off mid-switch: the mux may have moved."""
        ctrl.switch_to_host.side_effect = OSError(19, "No such device")
        with _access(), session as card:
            result = card.read(lambda: steps.append("read"))
        assert result.switch_failed and result.fate is CardFate.RETURNED
        assert "read" not in steps and "dut" in steps
        assert result.switch_failure_text() == (
            "SDWire switch failed: [Errno 19] No such device"
        )

    @pytest.mark.parametrize(
        "failing, fate, where",
        [
            ("switch_to_host", CardFate.UNKNOWN, "it may be on the host"),
            ("wait_for_host", CardFate.STUCK, "it is still on the host"),
        ],
    )
    def test_failed_switch_and_restore(self, session, ctrl, failing, fate, where):
        getattr(ctrl, failing).side_effect = OSError(19, "No such device")
        ctrl.switch_to_dut.side_effect = RuntimeError("not found")
        with _access(), session as card:
            result = card.read(lambda: "data")
        assert result.switch_failed and result.fate is fate
        assert result.switch_failure_text().endswith(f"(not found): {where}")

    def test_interrupt_hands_the_card_back_and_goes_on(self, session, steps):
        with _access(), pytest.raises(KeyboardInterrupt), session as card:
            card.read(_failing(KeyboardInterrupt()))
        assert steps[-2:] == ["dut", "claim stop"]

    def test_interrupt_of_an_umount_is_a_result(self, session, steps):
        interrupt = _interrupt()
        with _access(), session as card:
            result = card.read(_failing(interrupt))
        assert result.error is interrupt.card_write_error
        assert result.fate is CardFate.KEPT and "dut" not in steps

    def test_interrupt_goes_on_unless_the_front_end_reports_it(self, ctrl, steps):
        """The MCP server: Ctrl-C is for the process, not a tool's result.
        The card stays: its partition may still be mounted."""
        with _access(), pytest.raises(KeyboardInterrupt):
            with CardSession(ctrl, MagicMock()) as card:
                card.read(_failing(_interrupt()))
        assert "dut" not in steps

    def test_interrupted_wait_hands_the_card_back(self, ctrl, steps):
        """A media probe was cut short: nothing is mounted yet."""
        ctrl.wait_for_host.side_effect = _interrupt()
        with _access(), pytest.raises(KeyboardInterrupt):
            with CardSession(ctrl, MagicMock()) as card:
                card.read(lambda: steps.append("read"))
        assert steps == ["host", "dut"]

    def test_keepalive_handed_over_is_not_stopped(self, session, steps):
        with _access(), session as card:
            card.read(lambda: "data")
            handed = card.hand_over_keepalive()
        assert "claim stop" not in steps
        handed.stop()
        assert steps[-1] == "claim stop"

    def test_without_a_keepalive(self, ctrl):
        with _access(), CardSession(ctrl, MagicMock()) as card:
            assert card.read(lambda: 1).value == 1
            assert card.keepalive is None


@pytest.fixture
def board(ctrl, steps, monkeypatch):
    """A board that can be switched off, and a card that takes writes."""
    ctrl.refuse_if_busy.side_effect = lambda: steps.append("check")
    ctrl.get_block_device.side_effect = lambda **kw: "/dev/sdz"
    ctrl.flash_image.side_effect = lambda path, **kw: (
        steps.append("flash") or {"bytes_written": 3}
    )
    ctrl.update_files.side_effect = lambda *a, **kw: (
        steps.append("files") or {"copied": ["a"], "renamed": [], "deleted": []}
    )
    monkeypatch.setattr(
        "labctl.sdwire.power_guard.power_off_before_host_switch",
        lambda manager, sbc, no_plug_ok=False: steps.append("off"),
    )
    monkeypatch.setattr(
        "labctl.sdwire.writer.run_root_bounded",
        lambda *a, **kw: steps.append("partprobe"),
    )
    monkeypatch.setattr("time.sleep", lambda s: None)


@pytest.mark.usefixtures("board")
class TestWrite:
    def _flash(self, session, **options):
        with session as card:
            return card.flash("/i.img", manager=MagicMock(), **options)

    def test_flash_in_order(self, session, steps):
        seen = []
        result = self._flash(
            session,
            copies=[("/k", "a")],
            on_step=lambda stage, detail=None: seen.append(stage),
        )
        assert result.error is None and result.fate is CardFate.RETURNED
        assert result.value.image == {"bytes_written": 3}
        assert result.value.copied == ["a"]
        assert steps == [
            "claim start",
            "check",
            "off",
            "host",
            "flash",
            "partprobe",
            "files",
            "dut",
            "claim stop",
        ]
        assert seen == [
            Stage.POWER_OFF,
            Stage.SWITCH,
            Stage.USE,
            Stage.FLASH,
            Stage.FLASHED,
            Stage.REREAD,
            Stage.COPY,
            Stage.COPIED,
            Stage.RESTORE,
        ]

    def test_no_copies_leaves_the_partition_table_alone(self, session, steps):
        self._flash(session)
        assert "partprobe" not in steps and "files" not in steps

    def test_busy_card_is_refused_before_the_power_off(self, session, ctrl, steps):
        ctrl.refuse_if_busy.side_effect = writer.CardBusyError("dd is running")
        result = self._flash(session)
        assert result.stage is Stage.CHECK
        assert str(result.error) == "dd is running; nothing changed"
        assert result.fate is CardFate.NOT_SWITCHED
        assert steps == ["claim start", "claim stop"]

    def test_board_that_stays_on_keeps_its_card(self, session, steps, monkeypatch):
        monkeypatch.setattr(
            "labctl.sdwire.power_guard.power_off_before_host_switch",
            MagicMock(side_effect=RuntimeError("plug gone")),
        )
        result = self._flash(session)
        assert result.stage is Stage.POWER_OFF
        assert result.fate is CardFate.NOT_SWITCHED and "host" not in steps

    def test_card_that_never_shows_up(self, session, ctrl, steps):
        ctrl.get_block_device.side_effect = lambda **kw: None
        result = self._flash(session)
        assert isinstance(result.error, BlockDeviceMissing)
        assert ctrl.get_block_device.call_count == 2
        assert result.fate is CardFate.KEPT and "flash" not in steps

    @pytest.mark.parametrize(
        "error",
        [
            RuntimeError("Safety check failed"),
            CardWriteError("stalled", kind=writer.STALLED),
            CardWriteError("may run", kind=writer.TIMED_OUT, writer_stopped=False),
        ],
    )
    def test_failed_flash_keeps_the_card(self, session, ctrl, steps, error):
        ctrl.flash_image.side_effect = error
        result = self._flash(session)
        assert result.error is error and result.stage is Stage.USE
        assert result.fate is CardFate.KEPT and "dut" not in steps

    def test_failed_copy_after_a_good_flash_hands_the_card_back(
        self, session, ctrl, steps
    ):
        ctrl.update_files.side_effect = RuntimeError("no such file")
        result = self._flash(session, copies=[("/k", "a")])
        assert str(result.error) == "no such file"
        assert result.fate is CardFate.RETURNED and steps.count("dut") == 1

    def test_failed_copy_can_be_only_reported(self, session, ctrl):
        ctrl.update_files.side_effect = RuntimeError("no such file")
        result = self._flash(session, copies=[("/k", "a")], copy_error_fails=False)
        assert result.error is None and result.fate is CardFate.RETURNED
        assert str(result.value.copy_error) == "no such file"
        assert result.value.reread

    def test_partition_table_that_cannot_be_read_again(
        self, session, ctrl, monkeypatch
    ):
        monkeypatch.setattr(
            "labctl.sdwire.writer.run_root_bounded",
            MagicMock(side_effect=RuntimeError("no partprobe")),
        )
        result = self._flash(session, copies=[("/k", "a")], copy_error_fails=False)
        assert not result.value.reread
        assert str(result.value.copy_error) == "no partprobe"
        ctrl.update_files.assert_not_called()

    @pytest.mark.parametrize("copy_error_fails", [True, False])
    def test_copy_cut_short_keeps_the_card(
        self, session, ctrl, steps, copy_error_fails
    ):
        """Its boot partition may still be mounted."""
        ctrl.update_files.side_effect = CardWriteError("umount", kind=writer.STALLED)
        result = self._flash(
            session, copies=[("/k", "a")], copy_error_fails=copy_error_fails
        )
        assert result.fate is CardFate.KEPT and "dut" not in steps

    def test_failed_update_keeps_the_card(self, session, ctrl, steps):
        ctrl.update_files.side_effect = RuntimeError("no such file")
        with session as card:
            result = card.update(1, [], manager=MagicMock())
        assert result.fate is CardFate.KEPT and "dut" not in steps

    def test_update_passes_its_options_on(self, session, ctrl):
        with session as card:
            card.update(2, [("/k", "a")], manager=MagicMock(), deletes=["d"])
        ctrl.update_files.assert_called_once_with(2, [("/k", "a")], deletes=["d"])

    def test_failed_hand_back(self, session, ctrl):
        ctrl.switch_to_dut.side_effect = error = RuntimeError("not found")
        with session as card:
            result = card.update(1, [], manager=MagicMock())
        assert result.stage is Stage.RESTORE and result.fate is CardFate.STUCK
        assert result.error is error and result.restore_error is error

    def test_interrupts_are_held_around_the_write_only(self, ctrl, steps):
        @contextmanager
        def interrupts():
            steps.append("held")
            yield
            steps.append("released")

        self._flash(CardSession(ctrl, MagicMock(), interrupts=interrupts))
        assert steps == ["check", "off", "host", "held", "flash", "released", "dut"]

    def test_interrupted_flash_is_a_result(self, session, ctrl, steps):
        ctrl.flash_image.side_effect = interrupt = _interrupt()
        result = self._flash(session)
        assert result.error is interrupt.card_write_error
        assert result.fate is CardFate.KEPT and "dut" not in steps

    def test_interrupt_goes_on_unless_the_front_end_reports_it(
        self, ctrl, keepalive, steps
    ):
        """The MCP server: Ctrl-C is for the process, not a tool's result."""
        ctrl.flash_image.side_effect = _interrupt()
        with pytest.raises(KeyboardInterrupt):
            self._flash(CardSession(ctrl, MagicMock(), keepalive=keepalive))
        assert "dut" not in steps and steps[-1] == "claim stop"


class TestOutcome:
    @pytest.mark.parametrize(
        "kwargs, state, still_writing, refused",
        [
            ({"kind": "stalled"}, WriterState.STOPPED, False, False),
            (
                {"kind": "timed_out", "writer_stopped": False},
                WriterState.UNCONFIRMED,
                True,
                False,
            ),
            # Its partition is still mounted: nothing to wait for.
            ({"kind": "busy"}, WriterState.NEVER_RAN, False, True),
        ],
    )
    def test_from_keywords(self, kwargs, state, still_writing, refused):
        err = CardWriteError("x", **kwargs)
        assert err.outcome == CardOutcome(Cause(kwargs["kind"]), state)
        assert err.outcome.still_writing is still_writing
        assert err.outcome.refused is refused
        assert err.writer_stopped is not still_writing

    def test_another_write_is_still_writing(self):
        outcome = writer.CardBusyError("x").outcome
        assert outcome == CardOutcome(Cause.BUSY, WriterState.ANOTHER)
        assert outcome.refused and outcome.still_writing

    def test_kept_when_told_another_way(self):
        outcome = CardOutcome(
            Cause.STALLED, WriterState.UNCONFIRMED, 4096, stop_cut_short=True
        )
        err = CardWriteError("x", outcome=outcome).with_message("deploy failed: x")
        assert err.outcome is outcome and str(err) == "deploy failed: x"
        assert (err.kind, err.bytes_written) == ("stalled", 4096)

    def test_unknown_cause_refused(self):
        with pytest.raises(ValueError):
            CardWriteError("x", kind="tired")

    def test_refused_by_a_stopping_process_never_ran(self, monkeypatch):
        monkeypatch.setattr(writer, "stopping", "shutting down")
        with pytest.raises(CardWriteError) as info:
            writer.write_image(
                block_dev="/dev/null",
                block_size="4M",
                source_fd=-1,
                decompressor=None,
                timeout=1,
                stall_timeout=1,
            )
        assert info.value.outcome == CardOutcome(
            Cause.INTERRUPTED, WriterState.NEVER_RAN
        )


def test_importing_the_cli_does_not_import_the_controller():
    """#80: the CLI needs only the hash names when it is imported."""
    import subprocess
    import sys

    code = "import sys, labctl.cli; print('labctl.sdwire' in sys.modules)"
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    assert out.stdout.strip() == "False"
