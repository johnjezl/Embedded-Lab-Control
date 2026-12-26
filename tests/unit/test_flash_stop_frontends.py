"""flash_image on the CLI and MCP when the write stalls or can't be
stopped (#71): what they say, the card isn't switched, and the caller's
claim is renewed until the writer has exited.

The real SDWireController and writer run against the fake sudo/dd/xz/gzip
of test_sdwire_writer.py; only the SDWire device lookup is faked (its
"block device" is a file in tmp_path).
"""

import os
import signal
import threading
from time import monotonic, sleep
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from labctl.sdwire import writer
from tests.unit.test_mcp_claim_keepalive import (  # noqa: F401 (fixtures)
    _claim_as_caller,
    _count_touches,
    _keepalive_threads,
    keepalive_env,
)
from tests.unit.test_mcp_server import (  # noqa: F401 (fixtures)
    _skip_destructive_confirmation,
    manager,
    populated_manager,
)
from tests.unit.test_sdwire_writer import IMAGE, fakes  # noqa: F401

pytestmark = pytest.mark.allow_sudo  # only the fake (the fakes fixture)


@pytest.fixture
def card(fakes, tmp_path):  # noqa: F811
    """The SDWire's device answers with the fake card; its block device
    checks pass. Yields (fakes, device mock, image path)."""
    from labctl.sdwire.controller import SDWireController

    image = tmp_path / "big.img"
    image.write_bytes(IMAGE * 256)  # 16 MiB: four of dd's 4 MiB blocks
    device = MagicMock(block_dev=str(fakes.card))
    power = MagicMock()
    power.power_off.return_value = True
    with (
        patch("labctl.power.base.PowerController.from_plug", return_value=power),
        patch.object(SDWireController, "_get_device", return_value=device),
        patch("labctl.sdwire.controller._block_device_has_media", return_value=True),
        patch("labctl.sdwire.controller._validate_block_device"),
        patch("time.sleep"),
    ):
        yield fakes, device, image


def _kill_dd_when(fakes, condition, timeout=10):  # noqa: F811
    """In a thread: once ``condition()`` holds, the stuck fake dd's write
    "returns" (it is killed), as when the card is pulled."""
    seen = {}

    def run():
        end = monotonic() + timeout
        while monotonic() < end and not condition():
            sleep(0.05)
        seen["condition"] = condition()
        for pid in fakes.started("dd"):
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    t = threading.Thread(target=run, daemon=True)
    t.start()
    return t, seen


class TestMCP:
    def test_stalled_write_is_stopped_and_reported(
        self, keepalive_env, card  # noqa: F811
    ):
        from labctl.mcp_server import flash_image

        fk, device, image = card
        fk.configure(dd={"stall_after": 4 << 20})
        _claim_as_caller()
        result = flash_image(
            sbc_name="test-sbc-1", image_path=str(image), stall_timeout=1
        )
        assert result.startswith("Error: Flash stalled (no progress for 1s), and")
        assert "was stopped: dd has exited after 4194304 bytes" in result
        assert result.endswith("SD card left on host for inspection.")
        device.switch_dut.assert_not_called()
        assert not _keepalive_threads()

    def test_timed_out_write_is_stopped_and_reported(
        self, keepalive_env, card  # noqa: F811
    ):
        from labctl.mcp_server import flash_image

        fk, device, image = card
        fk.configure(dd={"delay": 0.6})
        result = flash_image(
            sbc_name="test-sbc-1", image_path=str(image), timeout=1, stall_timeout=5
        )
        assert result.startswith("Error: Flash timed out after 1s, and was stopped")
        device.switch_dut.assert_not_called()

    @pytest.mark.parametrize("partprobe_fails", [False, True])
    def test_malformed_post_flash_copy(
        self, keepalive_env, card, partprobe_fails  # noqa: F811
    ):
        """Skipped, and said so once its turn comes: not after a partition
        table that couldn't be read again."""
        from labctl.mcp_server import flash_image

        _, device, image = card
        run = writer.run_root_bounded

        def root(argv, **options):
            if "partprobe" not in argv:
                return run(argv, **options)
            if partprobe_fails:
                raise RuntimeError("no partprobe")

        with patch("labctl.sdwire.writer.run_root_bounded", root):
            result = flash_image(
                sbc_name="test-sbc-1",
                image_path=str(image),
                post_flash_copies=["no-destination"],
            )
        skipped = "Skipped invalid copy: no-destination"
        assert (skipped in result) is not partprobe_fails
        assert ("Post-flash copy error: no partprobe" in result) is partprobe_fails
        device.switch_dut.assert_called_once()

    def test_failed_sync_after_a_flash_hands_the_card_back(
        self, keepalive_env, card  # noqa: F811
    ):
        """sync ran and failed: nothing is left writing, so the board gets
        its card, and the copy error is only reported."""
        from labctl.mcp_server import flash_image
        from labctl.sdwire.controller import SDWireController

        _, device, image = card
        error = RuntimeError("sync failed: I/O error")
        with patch.object(SDWireController, "update_files", side_effect=error):
            result = flash_image(
                sbc_name="test-sbc-1",
                image_path=str(image),
                post_flash_copies=[f"{image}:kernel.img"],
            )
        assert "Post-flash copy error: sync failed: I/O error" in result
        device.switch_dut.assert_called_once()

    def test_keepalive_that_cannot_start_moves_nothing(
        self, keepalive_env, card  # noqa: F811
    ):
        """Before the power-off: the card must not go to a running board."""
        from labctl.mcp_server import flash_image

        _, device, image = card
        error = RuntimeError("can't start new thread")
        with patch("labctl.mcp_server._claim_keepalive", side_effect=error):
            result = flash_image(sbc_name="test-sbc-1", image_path=str(image))
        assert result == (
            "Error: can't start new thread. SD card left on host for inspection."
        )
        device.switch_dut.assert_not_called()
        device.switch_host.assert_not_called()

    def test_power_controller_error_after_a_flash(
        self, keepalive_env, card  # noqa: F811
    ):
        from labctl.mcp_server import flash_image
        from labctl.power.base import PowerController

        _, device, image = card
        power = PowerController.from_plug(None)  # the fixture's
        used = []

        def from_plug(plug):
            used.append(plug)
            if device.switch_dut.called:  # for the reboot
                raise RuntimeError("no kasa extra")
            return power

        with patch.object(PowerController, "from_plug", side_effect=from_plug):
            result = flash_image(
                sbc_name="test-sbc-1", image_path=str(image), reboot=True
            )
        assert result == "Error: no kasa extra"
        assert device.switch_dut.call_count == 2
        assert not _keepalive_threads()

    def test_unconfirmed_stop_keeps_the_claim_until_dd_exits(
        self, keepalive_env, card  # noqa: F811
    ):
        from labctl.mcp_server import flash_image

        fk, device, image = card
        fk.configure(dd={"hang": True, "ignore_term": "forever"})
        _claim_as_caller()
        calls, _ = _count_touches(keepalive_env)
        result = flash_image(
            sbc_name="test-sbc-1", image_path=str(image), stall_timeout=1
        )
        assert "could not be confirmed stopped" in result
        assert writer.BUSY_ADVICE in result
        assert "left on host for inspection" not in result
        assert "your claim on 'test-sbc-1' is renewed until the write has ended" in (
            result
        )
        device.switch_dut.assert_not_called()

        # The call has returned; the claim is still renewed meanwhile.
        before = len(calls)
        sleep(0.3)
        assert len(calls) > before
        assert _keepalive_threads()
        # The card is refused meanwhile, here and by switching.
        refused = flash_image(sbc_name="test-sbc-1", image_path=str(image))
        assert "is still running" in refused and writer.BUSY_ADVICE in refused

        _kill_dd_when(fk, lambda: True)
        end = monotonic() + 10
        while _keepalive_threads() and monotonic() < end:
            sleep(0.05)
        assert not _keepalive_threads()
        # Stopped renewing, not released: the claim is the caller's still.
        assert keepalive_env.get_open_claim("test-sbc-1") is not None
        assert writer.busy_reason(str(fk.card)) is None

    def test_unconfirmed_without_a_claim_says_so(
        self, keepalive_env, card  # noqa: F811
    ):
        from labctl.mcp_server import flash_image

        fk, _, image = card
        fk.configure(dd={"hang": True, "ignore_term": "forever"})
        result = flash_image(
            sbc_name="test-sbc-1", image_path=str(image), stall_timeout=1
        )
        assert "no claim of yours keeps 'test-sbc-1' reserved" in result
        assert not _keepalive_threads()  # nothing held: nothing to renew
        _kill_dd_when(fk, lambda: True)
        end = monotonic() + 10
        while writer.busy_reason(str(fk.card)) is not None and monotonic() < end:
            sleep(0.05)
        assert writer.busy_reason(str(fk.card)) is None

    @pytest.mark.parametrize("args", [{"timeout": 0}, {"stall_timeout": -1}])
    def test_bad_bounds_refused(self, keepalive_env, args):  # noqa: F811
        from labctl.mcp_server import flash_image

        result = flash_image(sbc_name="test-sbc-1", image_path="x.img", **args)
        assert result.startswith("Error:") and "positive" in result


@pytest.fixture
def cli_lab(tmp_path, card):  # noqa: F811
    from labctl.core.manager import get_manager
    from labctl.core.models import PlugType

    db_path = tmp_path / "labctl.db"
    config = tmp_path / "config.yaml"
    config.write_text(f"database_path: {db_path}\nclaims:\n  enabled: true\n")
    lab = get_manager(db_path)
    sbc = lab.create_sbc(name="pi-1", project="t")
    lab.assign_power_plug(sbc.id, PlugType.TASMOTA, "10.0.0.9", 2)
    dev = lab.create_sdwire_device(name="sdw-1", serial_number="sdw-cli")
    lab.assign_sdwire(sbc.id, dev.id)
    power = MagicMock()
    power.power_off.return_value = True
    with patch("labctl.power.base.PowerController.from_plug", return_value=power):
        yield config, card


def _cli(config, *args):
    from labctl.cli import main

    return CliRunner().invoke(main, ["-c", str(config), *args])


class TestCLI:
    def test_keepalive_that_cannot_start_moves_nothing(self, cli_lab):
        config, (_, device, image) = cli_lab
        error = RuntimeError("can't start new thread")
        with patch("labctl.cli._sdwire_read_keepalive", side_effect=error):
            result = _cli(config, "sdwire", "flash", "pi-1", str(image))
        assert result.exit_code == 1
        assert result.output == (
            "Error: can't start new thread\nSD card left on host for inspection.\n"
        )
        device.switch_dut.assert_not_called()
        device.switch_host.assert_not_called()

    def test_stall_is_stopped_and_reported(self, cli_lab):
        config, (fk, device, image) = cli_lab
        fk.configure(dd={"stall_after": 4096})
        result = _cli(
            config, "sdwire", "flash", "pi-1", str(image), "--stall-timeout", "1"
        )
        assert result.exit_code == 1
        assert "Flash stalled (no progress for 1s), and was stopped" in result.output
        assert "SD card left on host for inspection." in result.output
        device.switch_dut.assert_not_called()

    def test_unconfirmed_waits_for_the_writer_with_the_claim(self, cli_lab):
        from labctl.core import claim_keepalive

        config, (fk, device, image) = cli_lab
        claimed = _cli(config, "claim", "pi-1", "--duration", "30m", "--reason", "r")
        assert claimed.exit_code == 0, claimed.output
        fk.configure(dd={"hang": True, "ignore_term": "forever"})

        def waiting():
            return any(
                t.name.startswith("card-reaper") for t in threading.enumerate()
            ) and any(
                t.name.startswith("claim-keepalive") for t in threading.enumerate()
            )

        _, seen = _kill_dd_when(fk, waiting)
        with patch.object(claim_keepalive, "MIN_INTERVAL_SECONDS", 0.01):
            result = _cli(
                config,
                "sdwire",
                "flash",
                "pi-1",
                str(image),
                "--stall-timeout",
                "1",
                "--timeout",
                "60",
            )
        assert seen["condition"], result.output
        assert result.exit_code == 1
        assert "could not be confirmed stopped" in result.output
        assert writer.BUSY_ADVICE in result.output
        assert "your claim on 'pi-1' is renewed until then" in result.output
        assert "The write has ended; the card can be switched again" in result.output
        assert "left on host for inspection" not in result.output
        device.switch_dut.assert_not_called()

    def test_bad_timeout_refused(self, cli_lab):
        config, (_, _, image) = cli_lab
        result = _cli(config, "sdwire", "flash", "pi-1", str(image), "--timeout", "0")
        assert result.exit_code == 2


def test_cli_update_waits_for_an_unconfirmed_flush(cli_lab):
    """`sdwire update`: a sync that couldn't be confirmed stopped is waited
    for, with the claim kept, as `sdwire flash` does."""
    config, (fk, device, image) = cli_lab
    _cli(config, "claim", "pi-1", "--duration", "30m", "--reason", "r")
    event = threading.Event()
    stuck = writer.CardWriteError(
        "sync after updating files didn't finish in 120s, and could not be "
        f"confirmed stopped: {writer.BUSY_ADVICE}",
        kind=writer.TIMED_OUT,
        writer_stopped=False,
        writer_exited=event,
    )
    threading.Timer(0.5, event.set).start()
    with patch(
        "labctl.sdwire.controller.SDWireController.update_files", side_effect=stuck
    ):
        result = _cli(
            config, "sdwire", "update", "pi-1", "-p", "1", "-d", "x", "--no-plug-ok"
        )
    assert result.exit_code == 1
    assert writer.BUSY_ADVICE in result.output
    assert "your claim on 'pi-1' is renewed until then" in result.output
    assert "The write has ended" in result.output
    device.switch_dut.assert_not_called()


def test_cli_refused_by_another_write_says_nothing_was_written(cli_lab):
    """A dd from another process is writing the card: the flash is refused
    before anything starts, and the CLI says that, not "incomplete"."""
    config, (fk, device, image) = cli_lab
    busy = writer.CardBusyError(
        f"dd is still writing /dev/sdz (pid 1): {writer.BUSY_ADVICE}"
    )
    with patch(
        "labctl.sdwire.controller.SDWireController.switch_to_host", side_effect=busy
    ):
        result = _cli(config, "sdwire", "flash", "pi-1", str(image))
    assert result.exit_code == 1
    assert "dd is still writing /dev/sdz" in result.output
    assert "Nothing of yours was written: run the command again" in result.output
    assert "incomplete" not in result.output


def test_mcp_refused_by_another_write_says_nothing_was_written(
    keepalive_env, card  # noqa: F811
):
    from labctl.mcp_server import flash_image

    fk, device, image = card
    busy = writer.CardBusyError(f"dd is still writing /dev/sdz: {writer.BUSY_ADVICE}")
    with patch(
        "labctl.sdwire.controller.SDWireController.switch_to_host", side_effect=busy
    ):
        result = flash_image(sbc_name="test-sbc-1", image_path=str(image))
    assert "Nothing was written or switched by this call" in result
    assert "left on host for inspection" not in result


def test_hangup_and_term_stop_like_ctrl_c():
    """SIGTERM/SIGHUP during a CLI card write raise KeyboardInterrupt (the
    writer is then stopped as for Ctrl-C); the handlers are restored."""
    import signal as sig

    from labctl.cli import _hangup_as_interrupt

    before = {s: sig.getsignal(s) for s in (sig.SIGTERM, sig.SIGHUP)}
    for s in (sig.SIGTERM, sig.SIGHUP):
        with pytest.raises(KeyboardInterrupt):
            with _hangup_as_interrupt():
                sig.raise_signal(s)
    assert {s: sig.getsignal(s) for s in before} == before


def test_mcp_post_flash_cut_short_leaves_the_card_on_the_host(
    keepalive_env, card, tmp_path  # noqa: F811
):
    """A post-flash copy whose umount was stopped (the partition may still
    be mounted): the card isn't switched back and the board isn't powered."""
    from labctl.mcp_server import flash_image

    fk, device, image = card
    stopped = writer.CardWriteError(
        "umount of /dev/x1 didn't finish in 120s; it was stopped",
        kind=writer.TIMED_OUT,
    )
    (tmp_path / "cfg.txt").write_text("x")
    with patch(
        "labctl.sdwire.controller.SDWireController.update_files", side_effect=stopped
    ):
        result = flash_image(
            sbc_name="test-sbc-1",
            image_path=str(image),
            post_flash_copies=[f"{tmp_path}/cfg.txt:cfg.txt"],
            reboot=True,
        )
    assert "umount of /dev/x1" in result
    assert "SD card left on host" in result
    device.switch_dut.assert_not_called()


# -- /code-review findings ----------------------------------------------------


def _umount_cut_short(stopped=True):
    return writer.CardWriteError(
        "umount of /dev/x1 didn't finish in 120s; it was stopped",
        kind=writer.TIMED_OUT,
        writer_stopped=stopped,
    )


def test_cli_read_with_cut_short_umount_leaves_the_card_on_the_host(cli_lab):
    """A stopped umount may leave the partition mounted: ls (cat, hash
    alike) must not switch the card back to the board under it."""
    config, (fk, device, image) = cli_lab
    from labctl.power.base import PowerState

    with (
        patch("labctl.power.base.PowerController.from_plug") as from_plug,
        patch(
            "labctl.sdwire.controller.SDWireController.list_files",
            side_effect=_umount_cut_short(),
        ),
    ):
        from_plug.return_value.get_state.return_value = PowerState.OFF
        result = _cli(config, "sdwire", "ls", "pi-1", "-p", "1")
    assert result.exit_code == 1
    assert "umount of /dev/x1" in result.output
    assert "SD card left on host (its partition may still be mounted" in result.output
    device.switch_dut.assert_not_called()


def test_mcp_read_with_cut_short_umount_leaves_the_card_on_the_host(
    keepalive_env, card  # noqa: F811
):
    from labctl.mcp_server import sdwire_cat

    fk, device, image = card
    from labctl.power.base import PowerState

    with (
        patch("labctl.power.base.PowerController.from_plug") as from_plug,
        patch(
            "labctl.sdwire.controller.SDWireController.read_file",
            side_effect=_umount_cut_short(),
        ),
    ):
        from_plug.return_value.get_state.return_value = PowerState.OFF
        result = sdwire_cat(sbc_name="test-sbc-1", partition=1, path="cfg.txt")
    assert "card_left_on_host" in result
    assert "The SD card stays on the host" in result
    device.switch_dut.assert_not_called()


def test_cli_flash_unreadable_image_fails_before_powering_off(cli_lab, tmp_path):
    """labctl, not root, reads the image now (#71): one it can't read is
    refused before the board is powered off (click checks it's readable)."""
    config, (fk, device, image) = cli_lab
    locked = tmp_path / "root-only.img"
    locked.write_bytes(b"x" * 1024)
    locked.chmod(0)
    if os.access(locked, os.R_OK):
        pytest.skip("running as root: the file stays readable")
    with patch("labctl.power.base.PowerController.from_plug") as from_plug:
        result = _cli(config, "sdwire", "flash", "pi-1", str(locked), "--yes")
    assert result.exit_code == 2
    assert "is not readable" in result.output
    from_plug.return_value.power_off.assert_not_called()
    device.switch_host.assert_not_called()


def test_controller_unopenable_image_is_a_runtimeerror(card, monkeypatch):
    """An image that can't be opened when the write starts (e.g. its mode
    changed after the CLI's check) is a RuntimeError the callers report."""
    from labctl.sdwire.controller import SDWireController

    fk, device, image = card

    def refuse(path, flags, *a):
        raise PermissionError(13, "Permission denied", path)

    monkeypatch.setattr("labctl.sdwire.controller.os.open", refuse)
    with pytest.raises(RuntimeError, match="Cannot read image .*Permission denied"):
        SDWireController("sdw-1").flash_image(str(image))


def test_cli_boot_test_interrupt_during_deploy_reports_the_card(cli_lab):
    """Ctrl-C (or SIGTERM/SIGHUP) while boot-test's deploy writes the card:
    the CLI says what became of the writer, not a traceback."""
    from labctl.core.manager import get_manager
    from labctl.core.models import PortType

    config, (fk, device, image) = cli_lab
    lab = get_manager(config.parent / "labctl.db")
    lab.assign_serial_port(
        lab.get_sbc_by_name("pi-1").id, PortType.CONSOLE, "/dev/lab/c", tcp_port=4100
    )
    interrupt = KeyboardInterrupt()
    interrupt.card_write_error = writer.CardWriteError(
        "sync was interrupted (KeyboardInterrupt); it was stopped",
        kind=writer.INTERRUPTED,
    )
    with patch("labctl.serial.boot_test.run_boot_test", side_effect=interrupt):
        result = _cli(
            config,
            "boot-test",
            "pi-1",
            "--image",
            str(image),
            "--dest",
            "k.img",
            "--expect",
            "login:",
        )
    assert result.exit_code == 1, result.output
    assert "sync was interrupted (KeyboardInterrupt); it was stopped" in result.output
    assert not isinstance(result.exception, KeyboardInterrupt)


def test_cli_read_ctrl_c_during_umount_leaves_the_card_on_the_host(cli_lab):
    """Ctrl-C while the read's umount runs (stopped, partition maybe still
    mounted): the card isn't switched back either."""
    from labctl.power.base import PowerState

    config, (fk, device, image) = cli_lab
    interrupt = KeyboardInterrupt()
    interrupt.card_write_error = writer.CardWriteError(
        "umount of /dev/x1 was interrupted (KeyboardInterrupt); it was stopped",
        kind=writer.INTERRUPTED,
    )
    with (
        patch("labctl.power.base.PowerController.from_plug") as from_plug,
        patch(
            "labctl.sdwire.controller.SDWireController.read_file", side_effect=interrupt
        ),
    ):
        from_plug.return_value.get_state.return_value = PowerState.OFF
        result = _cli(config, "sdwire", "cat", "pi-1", "-p", "1", "--path", "/cfg.txt")
    assert result.exit_code == 1, result.output
    assert "SD card left on host (its partition may still be mounted" in result.output
    device.switch_dut.assert_not_called()


def test_flash_reports_dd_count_for_a_compressed_image(card, tmp_path):
    """bytes_written is what dd wrote (the expanded image), not the size
    of the .xz file."""
    from labctl.sdwire.controller import SDWireController

    fk, device, image = card
    packed = tmp_path / "img.img.xz"
    packed.write_bytes(b"\xfd7zXZ\x00" + b"x" * 100)
    with patch("labctl.sdwire.writer.write_image", return_value=5 * 2**30) as wi:
        result = SDWireController("sdw-1").flash_image(str(packed))
    assert wi.call_args.kwargs["decompressor"] == ["xz", "-dc"]
    assert result["bytes_written"] == 5 * 2**30


# -- third /code-review ---------------------------------------------------------


def test_hangup_detaches_output_before_stopping(monkeypatch):
    """SIGHUP (the terminal closed): output goes to /dev/null first, so
    the messages and the wait that follow can't die on EIO."""
    import signal as sig

    from labctl import cli

    detached = []
    monkeypatch.setattr(cli, "_detach_output", lambda: detached.append(1))
    with pytest.raises(KeyboardInterrupt):
        with cli._hangup_as_interrupt():
            sig.raise_signal(sig.SIGHUP)
    assert detached == [1]
    with pytest.raises(KeyboardInterrupt):
        with cli._hangup_as_interrupt():
            sig.raise_signal(sig.SIGTERM)
    assert detached == [1]  # SIGTERM: the terminal is still there


def test_hangup_while_waiting_keeps_waiting_with_the_claim(monkeypatch, capsys):
    """A closed terminal during the wait for an unconfirmed writer doesn't
    end it: the keepalive goes on until the writer has exited."""
    import signal as sig

    from labctl import cli

    detached = []
    monkeypatch.setattr(cli, "_detach_output", lambda: detached.append(1))
    before = sig.getsignal(sig.SIGHUP)
    calls = []

    def wait_for_writer(timeout=None):
        calls.append(timeout)
        if len(calls) == 1:
            sig.raise_signal(sig.SIGHUP)
            return False
        return True

    err = writer.CardWriteError("x", kind=writer.STALLED, writer_stopped=False)
    monkeypatch.setattr(err, "wait_for_writer", wait_for_writer)
    keepalive = MagicMock(held=True)
    cli._wait_for_card_writer(err, keepalive, "pi-1")
    assert detached == [1] and len(calls) == 2
    assert "The write has ended" in capsys.readouterr().err
    keepalive.stop.assert_not_called()
    assert sig.getsignal(sig.SIGHUP) == before


def test_card_on_host_does_not_probe_a_busy_card(monkeypatch):
    """A card a writer is still on: no root `dd if=` probe joins its stuck
    I/O; it is reported on the host, and the read is then refused."""
    from labctl.sdwire.controller import SDWireController

    ctrl = SDWireController("sdw-b")
    monkeypatch.setattr(ctrl, "_block_node", lambda: "/dev/sdq")
    probe = MagicMock()
    monkeypatch.setattr(SDWireController, "_probe_media", probe)
    event = threading.Event()
    writer._mark_busy(("sdw-b",), "dd writing /dev/sdq", event)
    try:
        assert ctrl.card_on_host() is True
        probe.assert_not_called()
    finally:
        event.set()
        writer._clear_busy(("sdw-b",), event)


def test_cli_wait_for_another_write_says_nothing_was_switched(capsys):
    from labctl import cli

    event = threading.Event()
    event.set()
    err = writer.CardBusyError("dd writing /dev/sdz is still running", event)
    cli._wait_for_card_writer(err, None, "pi-1")
    out = capsys.readouterr().err
    assert "Another write is still on the SD card; this command didn't" in out
    assert "The SD card stays on the host" not in out


def test_mcp_update_with_stopped_umount_keeps_the_card_on_the_host(
    keepalive_env, card, tmp_path  # noqa: F811
):
    from labctl.mcp_server import sdwire_update

    fk, device, image = card
    (tmp_path / "cfg.txt").write_text("x")
    stopped = writer.CardWriteError(
        "umount of /dev/x1 didn't finish in 120s; it was stopped",
        kind=writer.TIMED_OUT,
    )
    with patch(
        "labctl.sdwire.controller.SDWireController.update_files", side_effect=stopped
    ):
        result = sdwire_update(
            sbc_name="test-sbc-1",
            partition=1,
            copies=[f"{tmp_path}/cfg.txt:cfg.txt"],
        )
    assert "umount of /dev/x1" in result
    assert "The SD card stays on the host (its partition may still be mounted" in result
    device.switch_dut.assert_not_called()


def test_cli_ls_keeps_the_claim_while_waiting_for_an_unconfirmed_umount(cli_lab):
    """ls holds the user's claim like cat and hash: an umount that can't
    be confirmed stopped is waited for with the claim renewed."""
    from labctl.core import claim_keepalive
    from labctl.power.base import PowerState

    config, (fk, device, image) = cli_lab
    claimed = _cli(config, "claim", "pi-1", "--duration", "30m", "--reason", "r")
    assert claimed.exit_code == 0, claimed.output
    event = threading.Event()
    stuck = writer.CardWriteError(
        "umount of /dev/x1 didn't finish in 120s, and could not be confirmed",
        kind=writer.TIMED_OUT,
        writer_stopped=False,
        writer_exited=event,
    )
    threading.Timer(0.5, event.set).start()
    renewals = []
    real = claim_keepalive.ClaimKeepalive.start

    def start(self):
        renewals.append(self)
        return real(self)

    with (
        patch("labctl.power.base.PowerController.from_plug") as from_plug,
        patch(
            "labctl.sdwire.controller.SDWireController.list_files", side_effect=stuck
        ),
        patch.object(claim_keepalive.ClaimKeepalive, "start", start),
    ):
        from_plug.return_value.get_state.return_value = PowerState.OFF
        result = _cli(config, "sdwire", "ls", "pi-1", "-p", "1")
    assert result.exit_code == 1, result.output
    assert "your claim on 'pi-1' is renewed until then" in result.output
    assert renewals and renewals[0].held
    device.switch_dut.assert_not_called()


@pytest.mark.parametrize("command", ["ls", "cat", "hash"])
def test_cli_read_interrupted_while_it_waits_for_the_card(cli_lab, command):
    """Ctrl-C while a media probe runs that can't be confirmed stopped: the
    claim is renewed until the probe has exited."""
    from labctl.power.base import PowerState

    config, (_, device, _) = cli_lab
    event = threading.Event()
    interrupt = KeyboardInterrupt()
    interrupt.card_write_error = writer.CardWriteError(
        "the probe was interrupted, and could not be confirmed stopped",
        kind=writer.INTERRUPTED,
        writer_stopped=False,
        writer_exited=event,
    )
    threading.Timer(0.3, event.set).start()
    exited_first = []
    keepalive = MagicMock(held=True)
    keepalive.stop.side_effect = lambda: exited_first.append(event.is_set())
    args = ["-p", "1"] if command == "ls" else ["-p", "1", "--path", "/f"]
    with (
        patch("labctl.power.base.PowerController.from_plug") as from_plug,
        patch(
            "labctl.sdwire.controller.SDWireController.wait_for_host",
            side_effect=interrupt,
        ),
        patch("labctl.cli._sdwire_read_keepalive", return_value=keepalive),
    ):
        from_plug.return_value.get_state.return_value = PowerState.OFF
        result = _cli(config, "sdwire", command, "pi-1", *args)
    assert result.exit_code == 1, result.output
    assert "your claim on 'pi-1' is renewed until then" in result.output
    assert exited_first == [True]
    device.switch_dut.assert_not_called()


def test_mcp_ls_hands_its_claim_keepalive_to_a_held_card(
    keepalive_env, card  # noqa: F811
):
    """sdwire_ls passes its keepalive (not None) when the umount can't be
    confirmed stopped, so the caller's claim is renewed until it ends."""
    from labctl import mcp_server
    from labctl.power.base import PowerState

    fk, device, image = card
    stuck = writer.CardWriteError(
        "umount stuck", kind=writer.TIMED_OUT, writer_stopped=False
    )
    seen = []

    def held(err, keepalive, sbc_name):
        seen.append(keepalive)
        return '{"error": "card_left_on_host"}', False

    with (
        patch("labctl.power.base.PowerController.from_plug") as from_plug,
        patch(
            "labctl.sdwire.controller.SDWireController.list_files", side_effect=stuck
        ),
        patch.object(mcp_server, "_card_held_read_error", held),
    ):
        from_plug.return_value.get_state.return_value = PowerState.OFF
        result = mcp_server.sdwire_ls(sbc_name="test-sbc-1", partition=1)
    assert "card_left_on_host" in result
    assert seen and seen[0] is not None
    device.switch_dut.assert_not_called()


def test_mcp_flash_on_a_busy_card_leaves_the_board_on(
    keepalive_env, card  # noqa: F811
):
    """Another write is still on the card: refused before the board is
    powered off, and the result says nothing changed."""
    from labctl.mcp_server import flash_image

    fk, device, image = card
    busy = writer.CardBusyError(f"dd is still writing /dev/sdz: {writer.BUSY_ADVICE}")
    with (
        patch("labctl.power.base.PowerController.from_plug") as from_plug,
        patch(
            "labctl.sdwire.controller.SDWireController.refuse_if_busy", side_effect=busy
        ),
    ):
        result = flash_image(sbc_name="test-sbc-1", image_path=str(image))
    assert "dd is still writing /dev/sdz" in result and "nothing changed" in result
    from_plug.return_value.power_off.assert_not_called()
    device.switch_ts.assert_not_called()


def test_cli_update_on_a_busy_card_leaves_the_board_on(cli_lab, tmp_path):
    config, (fk, device, image) = cli_lab
    (tmp_path / "cfg.txt").write_text("x")
    busy = writer.CardBusyError(f"dd is still writing /dev/sdz: {writer.BUSY_ADVICE}")
    with (
        patch("labctl.power.base.PowerController.from_plug") as from_plug,
        patch(
            "labctl.sdwire.controller.SDWireController.refuse_if_busy", side_effect=busy
        ),
    ):
        result = _cli(
            config,
            "sdwire",
            "update",
            "pi-1",
            "-p",
            "1",
            "-c",
            f"{tmp_path}/cfg.txt:cfg.txt",
            "--yes",
        )
    assert result.exit_code == 1, result.output
    assert "nothing changed" in result.output
    assert "Powering off" not in result.output
    from_plug.return_value.power_off.assert_not_called()
