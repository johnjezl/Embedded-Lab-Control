"""labctl.sdwire.session: the one SD card sequence behind the CLI and MCP
(#129, D034), and the typed outcome of a write or flush."""

from unittest.mock import MagicMock, patch

import pytest

from labctl.sdwire import writer
from labctl.sdwire.power_guard import NO_PLUG, BoardOffCheck
from labctl.sdwire.session import CardFate, CardSession, Stage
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
def session(ctrl, steps):
    keepalive = MagicMock()
    keepalive.stop.side_effect = lambda: steps.append("claim stop")

    def start():
        steps.append("claim start")
        return keepalive

    return CardSession(ctrl, MagicMock(), keepalive=start)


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
        interrupt = KeyboardInterrupt()
        interrupt.card_write_error = CardWriteError(
            "umount interrupted", kind=writer.INTERRUPTED
        )
        with _access(), session as card:
            result = card.read(_failing(interrupt))
        assert result.error is interrupt.card_write_error
        assert result.fate is CardFate.KEPT and "dut" not in steps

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
