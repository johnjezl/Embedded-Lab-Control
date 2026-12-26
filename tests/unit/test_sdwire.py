"""Unit tests for SDWire controller."""

import json
import os
import subprocess
import sys
import threading
import types
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import pytest

from labctl.sdwire.controller import SDWireController
from labctl.sdwire.writer import TIMED_OUT, CardWriteError

# Every test here runs against the sys.modules stub (tests/conftest.py), so the
# suite passes without the optional sdwire package (which needs Python >= 3.12).
pytestmark = pytest.mark.usefixtures("sdwire_stub")


class TestSDWireController:
    """Tests for SDWireController."""

    def test_init(self):
        """Test controller initialization."""
        ctrl = SDWireController("bdgrd_sdwirec_522")
        assert ctrl.serial_number == "bdgrd_sdwirec_522"

    def test_get_device_not_found(self):
        """Test _get_device raises when device not connected."""
        ctrl = SDWireController("nonexistent_serial")

        with patch("sdwire.backend.detect.get_sdwirec_devices", return_value=[]):
            with patch("sdwire.backend.detect.get_sdwire_devices", return_value=[]):
                with pytest.raises(RuntimeError, match="not found"):
                    ctrl._get_device()

    def test_get_device_found(self):
        """Test _get_device returns matching device."""
        ctrl = SDWireController("test_serial")

        mock_dev = MagicMock()
        mock_dev.serial_string = "test_serial"

        with patch(
            "sdwire.backend.detect.get_sdwirec_devices", return_value=[mock_dev]
        ):
            with patch("sdwire.backend.detect.get_sdwire_devices", return_value=[]):
                result = ctrl._get_device()

        assert result is mock_dev

    def test_get_device_skips_non_matching(self):
        """Test _get_device skips devices with wrong serial."""
        ctrl = SDWireController("target_serial")

        other_dev = MagicMock()
        other_dev.serial_string = "other_serial"

        target_dev = MagicMock()
        target_dev.serial_string = "target_serial"

        with patch(
            "sdwire.backend.detect.get_sdwirec_devices", return_value=[other_dev]
        ):
            with patch(
                "sdwire.backend.detect.get_sdwire_devices", return_value=[target_dev]
            ):
                result = ctrl._get_device()

        assert result is target_dev

    def test_switch_to_dut(self):
        """Test switch_to_dut calls device.switch_dut()."""
        ctrl = SDWireController("test_serial")

        mock_dev = MagicMock()
        mock_dev.serial_string = "test_serial"

        with patch.object(ctrl, "_get_device", return_value=mock_dev):
            ctrl.switch_to_dut()

        mock_dev.switch_dut.assert_called_once()

    def test_switch_to_host(self):
        """Test switch_to_host calls device.switch_ts()."""
        ctrl = SDWireController("test_serial")

        mock_dev = MagicMock()
        mock_dev.serial_string = "test_serial"

        with patch.object(ctrl, "_get_device", return_value=mock_dev):
            ctrl.switch_to_host()

        mock_dev.switch_ts.assert_called_once()

    def test_get_block_device(self):
        """Test get_block_device returns block_dev attribute."""
        ctrl = SDWireController("test_serial")

        mock_dev = MagicMock()
        mock_dev.serial_string = "test_serial"
        mock_dev.block_dev = "/dev/sdb"

        with patch.object(ctrl, "_get_device", return_value=mock_dev):
            with patch(
                "labctl.sdwire.controller._block_device_has_media", return_value=True
            ):
                result = ctrl.get_block_device()

        assert result == "/dev/sdb"

    def test_get_block_device_none(self):
        """Test get_block_device returns None when not available."""
        ctrl = SDWireController("test_serial")

        mock_dev = MagicMock(spec=[])  # No block_dev attribute

        with patch.object(ctrl, "_get_device", return_value=mock_dev):
            result = ctrl.get_block_device()

        assert result is None

    def test_get_block_device_skips_zero_size(self):
        """Test get_block_device returns None for stale devices with no media."""
        ctrl = SDWireController("test_serial")

        mock_dev = MagicMock()
        mock_dev.serial_string = "test_serial"
        mock_dev.block_dev = "/dev/sdc"

        with patch.object(ctrl, "_get_device", return_value=mock_dev):
            with patch(
                "labctl.sdwire.controller._block_device_has_media", return_value=False
            ):
                result = ctrl.get_block_device()

        assert result is None

    def test_get_block_device_returns_valid(self):
        """Test get_block_device returns library result when it has media."""
        ctrl = SDWireController("test_serial")

        mock_dev = MagicMock()
        mock_dev.serial_string = "test_serial"
        mock_dev.block_dev = "/dev/sdb"

        with patch.object(ctrl, "_get_device", return_value=mock_dev):
            with patch(
                "labctl.sdwire.controller._block_device_has_media", return_value=True
            ):
                result = ctrl.get_block_device()

        assert result == "/dev/sdb"

    def test_get_block_device_device_not_found(self):
        """Test get_block_device returns None when device not connected."""
        ctrl = SDWireController("missing_serial")

        with patch.object(ctrl, "_get_device", side_effect=RuntimeError("not found")):
            result = ctrl.get_block_device()

        assert result is None

    def test_switch_to_dut_device_not_connected(self):
        """Test switch_to_dut raises when device not connected."""
        ctrl = SDWireController("missing_serial")

        with patch.object(ctrl, "_get_device", side_effect=RuntimeError("not found")):
            with pytest.raises(RuntimeError, match="not found"):
                ctrl.switch_to_dut()

    def test_switch_to_host_device_not_connected(self):
        """Test switch_to_host raises when device not connected."""
        ctrl = SDWireController("missing_serial")

        with patch.object(ctrl, "_get_device", side_effect=RuntimeError("not found")):
            with pytest.raises(RuntimeError, match="not found"):
                ctrl.switch_to_host()

    def test_flash_image_no_block_device(self):
        """Test flash_image raises when no block device found."""
        ctrl = SDWireController("test_serial")

        with patch.object(ctrl, "get_block_device", return_value=None):
            with pytest.raises(RuntimeError, match="Cannot determine block device"):
                ctrl.flash_image("/path/to/image.img")

    def test_flash_image_success(self, tmp_path):
        """flash_image hands the open image to the writer (raw: no
        decompressor, a bound scaled to its size) and returns the result."""
        from labctl.sdwire import writer

        image = tmp_path / "image.img"
        image.write_bytes(b"x" * 1024)
        ctrl = SDWireController("test_serial")

        with (
            patch.object(ctrl, "get_block_device", return_value="/dev/sdb"),
            patch("labctl.sdwire.controller._validate_block_device"),
            patch("labctl.sdwire.writer.write_image", return_value=1024) as write,
        ):
            result = ctrl.flash_image(str(image))

        kwargs = write.call_args.kwargs
        assert kwargs["block_dev"] == "/dev/sdb"
        assert kwargs["decompressor"] is None
        assert kwargs["timeout"] == writer.default_flash_timeout(1024, False)
        assert kwargs["stall_timeout"] == writer.DEFAULT_STALL_SECONDS
        assert result["bytes_written"] == 1024
        assert result["elapsed_seconds"] >= 0
        assert result["block_device"] == "/dev/sdb"

    def test_flash_image_dd_fails(self, tmp_path):
        """The writer's error reaches the caller unchanged."""
        from labctl.sdwire.writer import FAILED, CardWriteError

        image = tmp_path / "image.img"
        image.write_bytes(b"x")
        ctrl = SDWireController("test_serial")
        err = CardWriteError("Flash failed: dd failed: boom", kind=FAILED)

        with (
            patch.object(ctrl, "get_block_device", return_value="/dev/sdb"),
            patch("labctl.sdwire.controller._validate_block_device"),
            patch("labctl.sdwire.writer.write_image", side_effect=err),
        ):
            with pytest.raises(CardWriteError, match="dd failed: boom"):
                ctrl.flash_image(str(image), timeout=5, stall_timeout=3)


class TestUpdateFiles:
    """Tests for SDWireController.update_files."""

    def test_update_files_no_block_device(self):
        """Test update_files raises when no block device found."""
        ctrl = SDWireController("test_serial")

        with patch.object(ctrl, "get_block_device", return_value=None):
            with pytest.raises(RuntimeError, match="Cannot determine block device"):
                ctrl.update_files(1, [("src.bin", "dest.bin")])

    def test_update_files_mount_fails(self):
        """Test update_files raises when mount fails."""
        import subprocess

        ctrl = SDWireController("test_serial")

        with patch.object(ctrl, "get_block_device", return_value="/dev/sdb"):
            with patch("labctl.sdwire.controller.subprocess.run") as mock_run:
                mock_run.side_effect = subprocess.CalledProcessError(
                    1, "mount", stderr="mount: permission denied"
                )
                with patch("tempfile.mkdtemp", return_value="/tmp/labctl-test"):
                    with patch("os.rmdir"):
                        with pytest.raises(RuntimeError, match="Failed to mount"):
                            ctrl.update_files(1, [("src.bin", "dest.bin")])

    def test_update_files_success(self, root_bounded):
        """Test update_files mounts, copies, unmounts."""
        ctrl = SDWireController("test_serial")

        with patch.object(ctrl, "get_block_device", return_value="/dev/sdb"):
            with patch("labctl.sdwire.controller.subprocess.run") as mock_run:
                with patch("tempfile.mkdtemp", return_value="/tmp/labctl-test"):
                    with patch("shutil.copy2") as mock_copy:
                        with patch("os.rmdir"):
                            with patch("os.path.exists", return_value=True):
                                result = ctrl.update_files(
                                    1,
                                    [("local.bin", "kernel.img")],
                                )

        assert result == {"copied": ["kernel.img"], "renamed": [], "deleted": []}
        # Verify mount was called with correct partition
        mount_call = mock_run.call_args_list[0]
        mount_cmd = mount_call[0][0]
        assert mount_cmd[0:3] == ["sudo", "-n", "mount"]
        assert "-o" in mount_cmd
        assert "/dev/sdb1" in mount_cmd
        assert "/tmp/labctl-test" in mount_cmd
        # Verify copy
        mock_copy.assert_called_once()
        # Verify unmount (bounded, #71), then the flush
        assert root_bounded == [
            ["sudo", "-n", "umount", "/tmp/labctl-test"],
            ["sudo", "-n", "sync"],
        ]

    def test_update_files_multiple(self):
        """Test update_files copies multiple files."""
        ctrl = SDWireController("test_serial")

        with patch.object(ctrl, "get_block_device", return_value="/dev/sdb"):
            with patch("labctl.sdwire.controller.subprocess.run"):
                with patch("tempfile.mkdtemp", return_value="/tmp/labctl-test"):
                    with patch("shutil.copy2"):
                        with patch("os.rmdir"):
                            with patch("os.path.exists", return_value=True):
                                result = ctrl.update_files(
                                    1,
                                    [
                                        ("a.bin", "kernel.img"),
                                        ("b.txt", "config.txt"),
                                    ],
                                )

        assert result["copied"] == ["kernel.img", "config.txt"]

    def test_update_files_rename(self):
        """Test update_files renames files."""
        ctrl = SDWireController("test_serial")

        def exists_side_effect(path):
            # Source exists, destination does not
            return path != "/tmp/labctl-test/new.bin"

        with patch.object(ctrl, "get_block_device", return_value="/dev/sdb"):
            with patch("labctl.sdwire.controller.subprocess.run"):
                with patch("tempfile.mkdtemp", return_value="/tmp/labctl-test"):
                    with patch("os.rmdir"):
                        with patch("os.path.exists", side_effect=exists_side_effect):
                            with patch("os.rename") as mock_rename:
                                result = ctrl.update_files(
                                    1,
                                    [],
                                    renames=[("old.bin", "new.bin")],
                                )

        assert result["renamed"] == ["old.bin -> new.bin"]
        mock_rename.assert_called_once_with(
            "/tmp/labctl-test/old.bin", "/tmp/labctl-test/new.bin"
        )

    def test_update_files_rename_source_missing(self):
        """Test rename raises when source file doesn't exist."""
        ctrl = SDWireController("test_serial")

        with patch.object(ctrl, "get_block_device", return_value="/dev/sdb"):
            with patch("labctl.sdwire.controller.subprocess.run"):
                with patch("tempfile.mkdtemp", return_value="/tmp/labctl-test"):
                    with patch("os.rmdir"):
                        with patch("os.path.exists", return_value=False):
                            with pytest.raises(RuntimeError, match="not found"):
                                ctrl.update_files(
                                    1,
                                    [],
                                    renames=[("missing.bin", "new.bin")],
                                )

    def test_update_files_rename_dest_exists(self):
        """Test rename raises when destination already exists."""
        ctrl = SDWireController("test_serial")

        with patch.object(ctrl, "get_block_device", return_value="/dev/sdb"):
            with patch("labctl.sdwire.controller.subprocess.run"):
                with patch("tempfile.mkdtemp", return_value="/tmp/labctl-test"):
                    with patch("os.rmdir"):
                        with patch("os.path.exists", return_value=True):
                            with pytest.raises(RuntimeError, match="already exists"):
                                ctrl.update_files(
                                    1,
                                    [],
                                    renames=[("old.bin", "existing.bin")],
                                )

    def test_update_files_delete(self):
        """Test update_files deletes files."""
        ctrl = SDWireController("test_serial")

        with patch.object(ctrl, "get_block_device", return_value="/dev/sdb"):
            with patch("labctl.sdwire.controller.subprocess.run"):
                with patch("tempfile.mkdtemp", return_value="/tmp/labctl-test"):
                    with patch("os.rmdir"):
                        with patch("os.path.exists", return_value=True):
                            with patch("os.path.isdir", return_value=False):
                                with patch("os.remove") as mock_remove:
                                    result = ctrl.update_files(
                                        1,
                                        [],
                                        deletes=["stale.txt"],
                                    )

        assert result["deleted"] == ["stale.txt"]
        mock_remove.assert_called_once_with("/tmp/labctl-test/stale.txt")

    def test_update_files_delete_missing(self):
        """Test delete raises when file doesn't exist."""
        ctrl = SDWireController("test_serial")

        with patch.object(ctrl, "get_block_device", return_value="/dev/sdb"):
            with patch("labctl.sdwire.controller.subprocess.run"):
                with patch("tempfile.mkdtemp", return_value="/tmp/labctl-test"):
                    with patch("os.rmdir"):
                        with patch("os.path.exists", return_value=False):
                            with pytest.raises(RuntimeError, match="not found"):
                                ctrl.update_files(
                                    1,
                                    [],
                                    deletes=["missing.txt"],
                                )

    def test_update_files_delete_directory_rejected(self):
        """Test delete raises when target is a directory."""
        ctrl = SDWireController("test_serial")

        with patch.object(ctrl, "get_block_device", return_value="/dev/sdb"):
            with patch("labctl.sdwire.controller.subprocess.run"):
                with patch("tempfile.mkdtemp", return_value="/tmp/labctl-test"):
                    with patch("os.rmdir"):
                        with patch("os.path.exists", return_value=True):
                            with patch("os.path.isdir", return_value=True):
                                with pytest.raises(
                                    RuntimeError, match="is a directory"
                                ):
                                    ctrl.update_files(
                                        1,
                                        [],
                                        deletes=["somedir"],
                                    )

    def test_update_files_combined_operations(self):
        """Test copy, rename, and delete in one call."""
        ctrl = SDWireController("test_serial")

        def exists_side_effect(path):
            # Rename destination doesn't exist yet
            return path != "/tmp/labctl-test/a.bin.bak"

        with patch.object(ctrl, "get_block_device", return_value="/dev/sdb"):
            with patch("labctl.sdwire.controller.subprocess.run"):
                with patch("tempfile.mkdtemp", return_value="/tmp/labctl-test"):
                    with patch("shutil.copy2"):
                        with patch("os.rmdir"):
                            with patch(
                                "os.path.exists", side_effect=exists_side_effect
                            ):
                                with patch("os.path.isdir", return_value=False):
                                    with patch("os.rename"):
                                        with patch("os.remove"):
                                            result = ctrl.update_files(
                                                1,
                                                [("src.bin", "kernel.img")],
                                                renames=[("a.bin", "a.bin.bak")],
                                                deletes=["old.txt"],
                                            )

        assert result["copied"] == ["kernel.img"]
        assert result["renamed"] == ["a.bin -> a.bin.bak"]
        assert result["deleted"] == ["old.txt"]

    def test_update_files_unmounts_on_copy_error(self, root_bounded):
        """Test that unmount runs even if copy fails."""
        ctrl = SDWireController("test_serial")

        with patch.object(ctrl, "get_block_device", return_value="/dev/sdb"):
            with patch("labctl.sdwire.controller.subprocess.run"):
                with patch("tempfile.mkdtemp", return_value="/tmp/labctl-test"):
                    with patch("shutil.copy2", side_effect=OSError("disk full")):
                        with patch("os.rmdir"):
                            with patch("os.path.exists", return_value=True):
                                with pytest.raises(OSError, match="disk full"):
                                    ctrl.update_files(1, [("a.bin", "b.bin")])

        # Unmount should still have been called
        assert [c[2] for c in root_bounded] == ["umount"]

    def test_update_files_path_traversal_copy(self):
        """Test that path traversal in copy dest is rejected."""
        ctrl = SDWireController("test_serial")

        with patch.object(ctrl, "get_block_device", return_value="/dev/sdb"):
            with patch("labctl.sdwire.controller.subprocess.run"):
                with patch("tempfile.mkdtemp", return_value="/tmp/labctl-test"):
                    with patch("os.rmdir"):
                        with pytest.raises(RuntimeError, match="Path traversal"):
                            ctrl.update_files(
                                1,
                                [("local.bin", "../../etc/passwd")],
                            )

    def test_update_files_path_traversal_rename(self):
        """Test that path traversal in rename is rejected."""
        ctrl = SDWireController("test_serial")

        with patch.object(ctrl, "get_block_device", return_value="/dev/sdb"):
            with patch("labctl.sdwire.controller.subprocess.run"):
                with patch("tempfile.mkdtemp", return_value="/tmp/labctl-test"):
                    with patch("os.rmdir"):
                        with pytest.raises(RuntimeError, match="Path traversal"):
                            ctrl.update_files(
                                1,
                                [],
                                renames=[("ok.bin", "../../../etc/shadow")],
                            )

    def test_update_files_path_traversal_delete(self):
        """Test that path traversal in delete is rejected."""
        ctrl = SDWireController("test_serial")

        with patch.object(ctrl, "get_block_device", return_value="/dev/sdb"):
            with patch("labctl.sdwire.controller.subprocess.run"):
                with patch("tempfile.mkdtemp", return_value="/tmp/labctl-test"):
                    with patch("os.rmdir"):
                        with pytest.raises(RuntimeError, match="Path traversal"):
                            ctrl.update_files(
                                1,
                                [],
                                deletes=["../../../etc/passwd"],
                            )


class TestNamesFollowTheCallersPath:
    """Callers read a resolved (checked) path but keep the name they gave.

    Review #1 of #14: a symlinked image or copy source must keep its
    format / file name, not take the resolved target's.
    """

    @staticmethod
    @contextmanager
    def _card(ctrl, card_dir):
        """Make update_files operate on a real directory as the 'card'
        (and never run its `sudo sync`, #50)."""
        from labctl.sdwire.controller import _MountedPartition

        @contextmanager
        def fake_mount(partition, mode="ro", owner_mount=False):
            yield _MountedPartition(str(card_dir), owner_mount=owner_mount)

        with (
            patch.object(ctrl, "host_mount", fake_mount),
            patch("labctl.sdwire.controller.subprocess.run"),
        ):
            yield

    def test_copy_into_directory_uses_source_name(self, tmp_path):
        card = tmp_path / "card"
        (card / "boot").mkdir(parents=True)
        src = tmp_path / "Image-6.1.55-g1a2b"
        src.write_text("kernel")
        ctrl = SDWireController("s")

        with (
            patch.object(ctrl, "get_block_device", return_value="/dev/sdx"),
            self._card(ctrl, card),
        ):
            ctrl.update_files(1, [(str(src), "boot")], source_names=["Image"])

        assert (card / "boot" / "Image").read_text() == "kernel"
        assert not (card / "boot" / "Image-6.1.55-g1a2b").exists()

    def test_without_source_names_behaviour_unchanged(self, tmp_path):
        card = tmp_path / "card"
        (card / "boot").mkdir(parents=True)
        src = tmp_path / "Image-6.1.55"
        src.write_text("kernel")
        ctrl = SDWireController("s")

        with (
            patch.object(ctrl, "get_block_device", return_value="/dev/sdx"),
            self._card(ctrl, card),
        ):
            ctrl.update_files(1, [(str(src), "boot")])

        assert (card / "boot" / "Image-6.1.55").exists()

    def test_explicit_file_destination_unaffected(self, tmp_path):
        card = tmp_path / "card"
        card.mkdir()
        src = tmp_path / "k-123"
        src.write_text("kernel")
        ctrl = SDWireController("s")

        with (
            patch.object(ctrl, "get_block_device", return_value="/dev/sdx"),
            self._card(ctrl, card),
        ):
            ctrl.update_files(1, [(str(src), "kernel8.img")], source_names=["x"])

        assert (card / "kernel8.img").read_text() == "kernel"

    def test_flash_format_follows_format_name(self, tmp_path):
        """build-4711 has no extension; format_name says .img.xz -> xz path."""
        from labctl.sdwire.controller import _validate_image_file

        blob = tmp_path / "build-4711"
        blob.write_bytes(b"\0")
        # Validation passes on the name, existence is checked on the path.
        _validate_image_file(str(blob), str(tmp_path / "latest.img.xz"))
        with pytest.raises(RuntimeError, match="Unsupported image format"):
            _validate_image_file(str(blob))

        ctrl = SDWireController("s")
        with (
            patch.object(ctrl, "get_block_device", return_value="/dev/sdx"),
            patch("labctl.sdwire.controller._validate_block_device"),
            patch("labctl.sdwire.writer.write_image", return_value=1) as write,
        ):
            ctrl.flash_image(str(blob), format_name="latest.img.xz")

        # decompress with xz, from the blob (opened by labctl)
        assert write.call_args.kwargs["decompressor"] == ["xz", "-dc"]


class TestCardOnHost:
    """card_on_host probes the reader instead of trusting the cached size.

    The cached /sys size lags a mux switch in both directions; a one-sector
    `sudo dd` read forces the kernel to re-check for media.
    """

    @staticmethod
    def _run(returncode=0, stderr=""):
        result = MagicMock()
        result.returncode = returncode
        result.stderr = stderr
        return result

    def _check(self, *, node="/dev/sdx", run=None, size_has_media=False):
        ctrl = SDWireController("s")
        # The probe runs through run_root_bounded (#71: no SIGKILL to sudo).
        target = "labctl.sdwire.writer.run_root_bounded"
        run_patch = (
            patch(target, side_effect=run)
            if isinstance(run, BaseException)
            else patch(target, return_value=run)
        )
        with (
            patch.object(ctrl, "_block_node", return_value=node),
            patch(
                "labctl.sdwire.controller._block_device_has_media",
                return_value=size_has_media,
            ),
            run_patch as mock_run,
        ):
            return ctrl.card_on_host(), mock_run

    def test_no_device_node_means_dut(self):
        on_host, run = self._check(node=None)
        assert on_host is False
        run.assert_not_called()

    def test_readable_media_means_host(self):
        on_host, run = self._check(run=self._run(0))
        assert on_host is True
        cmd = run.call_args.args[0]
        # Read-only probe: one sector to /dev/null, non-interactive sudo.
        assert cmd[:3] == ["sudo", "-n", "dd"]
        assert "if=/dev/sdx" in cmd and "of=/dev/null" in cmd
        assert "count=1" in cmd

    def test_probe_runs_in_c_locale(self):
        """dd's message is matched in English, so force LC_ALL=C."""
        _, run = self._check(run=self._run(0))
        assert run.call_args.kwargs["env"]["LC_ALL"] == "C"

    def test_just_switched_to_host_size_still_zero(self):
        """Review #2 finding 1: size not updated yet, card already readable."""
        on_host, _ = self._check(run=self._run(0), size_has_media=False)
        assert on_host is True

    def test_no_medium_with_stale_size_means_dut(self):
        """Review #1 finding: size still > 0 but the card is on the DUT."""
        stderr = "dd: failed to open '/dev/sdx': No medium found\n"
        on_host, _ = self._check(run=self._run(1, stderr), size_has_media=True)
        assert on_host is False

    @pytest.mark.parametrize("size_has_media", [True, False])
    def test_inconclusive_probe_falls_back_to_size(self, size_has_media):
        """e.g. no sudo rights: can't verify, use the cached size."""
        stderr = "sudo: a password is required\n"
        on_host, _ = self._check(
            run=self._run(1, stderr), size_has_media=size_has_media
        )
        assert on_host is size_has_media

    @pytest.mark.parametrize(
        "exc",
        [
            FileNotFoundError("sudo"),
            CardWriteError("media probe didn't finish in 10s", kind=TIMED_OUT),
        ],
    )
    def test_probe_unavailable_falls_back_to_size(self, exc):
        on_host, _ = self._check(run=exc, size_has_media=True)
        assert on_host is True


class TestWaitForHost:
    def test_returns_device_once_card_readable(self):
        ctrl = SDWireController("s")
        with (
            patch.object(ctrl, "card_on_host", side_effect=[False, False, True]),
            patch.object(ctrl, "get_block_device", return_value="/dev/sdx"),
            patch("time.sleep") as sleep,
        ):
            assert ctrl.wait_for_host(timeout=10, interval=0.5) == "/dev/sdx"
        assert sleep.call_count == 2

    def test_times_out(self):
        ctrl = SDWireController("s")
        clock = iter([0.0, 0.0, 5.0, 11.0])
        with (
            patch.object(ctrl, "card_on_host", return_value=False),
            patch("time.monotonic", side_effect=lambda: next(clock)),
            patch("time.sleep"),
        ):
            assert ctrl.wait_for_host(timeout=10) is None


class TestReadOnlyMountNeverReplaysJournal:
    """`-o ro` alone replays a dirty ext4/XFS/F2FS/btrfs journal (a write)."""

    @staticmethod
    def _fake_run(*, lsblk="", head=None, head_rc=0, mount_fails=False, log=None):
        """subprocess.run stand-in: lsblk, `sudo dd` signature read, mount."""

        def run(cmd, **kwargs):
            result = MagicMock()
            result.returncode = 0
            if cmd[0] == "lsblk":
                if isinstance(lsblk, BaseException):
                    raise lsblk
                result.stdout = f"{lsblk}\n"
            elif cmd[:3] == ["sudo", "-n", "dd"]:
                if isinstance(head, BaseException):
                    raise head
                result.returncode = head_rc
                result.stdout = head if head is not None else b""
            elif cmd[:3] == ["sudo", "-n", "mount"]:
                if log is not None:
                    log.append(cmd[cmd.index("-o") + 1])
                if mount_fails:
                    raise subprocess.CalledProcessError(32, cmd, stderr="nope")
            return result

        return run

    @staticmethod
    def _patched(run):
        """The stand-in for subprocess.run and for run_root_bounded (the
        signature read goes through it, #71)."""
        from contextlib import ExitStack

        stack = ExitStack()
        stack.enter_context(patch("subprocess.run", side_effect=run))
        stack.enter_context(
            patch("labctl.sdwire.writer.run_root_bounded", side_effect=run)
        )
        return stack

    @staticmethod
    def _image(fstype):
        """A fake partition head carrying `fstype`'s signature."""
        from labctl.sdwire.controller import _FS_PROBE_BYTES, _REPLAYING_FS_MAGIC

        data = bytearray(_FS_PROBE_BYTES)
        offset, magic = _REPLAYING_FS_MAGIC[fstype]
        data[offset : offset + len(magic)] = magic
        return bytes(data)

    @pytest.mark.parametrize(
        "fstype,expected",
        [
            ("ext4", [["noload"]]),
            ("ext3", [["noload"]]),
            ("xfs", [["norecovery"]]),
            ("f2fs", [["norecovery"]]),
            ("btrfs", [["rescue=nologreplay"], ["nologreplay"]]),
            ("vfat", [[]]),
        ],
    )
    def test_options_by_lsblk_fstype(self, fstype, expected):
        from labctl.sdwire.controller import _ro_no_replay

        with self._patched(self._fake_run(lsblk=fstype)):
            assert _ro_no_replay("/dev/sdx2") == expected

    @pytest.mark.parametrize(
        "magic_fs,expected",
        [
            ("ext4", [["noload"]]),
            ("xfs", [["norecovery"]]),
            ("f2fs", [["norecovery"]]),
            ("btrfs", [["rescue=nologreplay"], ["nologreplay"]]),
        ],
    )
    def test_udev_not_ready_signature_decides(self, magic_fs, expected):
        """Review #3 finding: lsblk empty right after a switch."""
        from labctl.sdwire.controller import _ro_no_replay

        run = self._fake_run(lsblk="", head=self._image(magic_fs))
        with self._patched(run):
            assert _ro_no_replay("/dev/sdx2") == expected

    def test_no_signature_means_plain_ro_is_safe(self):
        """e.g. vfat: no replaying signature, so plain ro."""
        from labctl.sdwire.controller import _FS_PROBE_BYTES, _ro_no_replay

        run = self._fake_run(lsblk="", head=bytes(_FS_PROBE_BYTES))
        with self._patched(run):
            assert _ro_no_replay("/dev/sdx1") == [[]]

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"head": b"", "head_rc": 1},  # dd failed
            {"head": FileNotFoundError("sudo")},  # no sudo
            {"head": CardWriteError("probe didn't finish in 10s", kind=TIMED_OUT)},
        ],
    )
    def test_type_undeterminable_never_plain_ro(self, kwargs):
        """Unknown type: noload only, no fallback to a replaying plain ro."""
        from labctl.sdwire.controller import _ro_no_replay

        run = self._fake_run(lsblk=FileNotFoundError("lsblk"), **kwargs)
        with self._patched(run):
            assert _ro_no_replay("/dev/sdx2") == [["noload"]]

    def test_signature_offsets(self):
        """Pin the on-disk magic locations against the format specs."""
        from labctl.sdwire.controller import _REPLAYING_FS_MAGIC

        assert _REPLAYING_FS_MAGIC["ext4"] == (1080, (0xEF53).to_bytes(2, "little"))
        assert _REPLAYING_FS_MAGIC["f2fs"] == (
            1024,
            (0xF2F52010).to_bytes(4, "little"),
        )
        assert _REPLAYING_FS_MAGIC["xfs"] == (0, b"XFSB")
        assert _REPLAYING_FS_MAGIC["btrfs"] == (0x10040, b"_BHRfS_M")

    def test_host_mount_ro_ext4_uses_noload(self):
        ctrl = SDWireController("s")
        mounts = []
        with (
            patch.object(ctrl, "get_block_device", return_value="/dev/sdx"),
            patch(
                "subprocess.run",
                side_effect=self._fake_run(lsblk="ext4", log=mounts),
            ),
        ):
            with ctrl.host_mount(2, mode="ro"):
                pass

        opts = mounts[0].split(",")
        assert opts[0] == "ro" and "noload" in opts

    def test_undeterminable_type_mount_failure_is_reported(self):
        """The reviewer's race: no blind retry with plain ro after a failure."""
        ctrl = SDWireController("s")
        mounts = []
        run = self._fake_run(
            lsblk="", head=b"", head_rc=1, mount_fails=True, log=mounts
        )
        with (
            patch.object(ctrl, "get_block_device", return_value="/dev/sdx"),
            patch("subprocess.run", side_effect=run),
        ):
            with pytest.raises(RuntimeError, match="Failed to mount"):
                with ctrl.host_mount(2, mode="ro"):
                    pass

        assert len(mounts) == 1 and "noload" in mounts[0]

    def test_rw_mount_unchanged(self):
        ctrl = SDWireController("s")
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            return MagicMock()

        with (
            patch.object(ctrl, "get_block_device", return_value="/dev/sdx"),
            patch("subprocess.run", side_effect=fake_run),
        ):
            with ctrl.host_mount(1, mode="rw"):
                pass

        assert not any(c[0] == "lsblk" for c in calls)
        mount = next(c for c in calls if c[:3] == ["sudo", "-n", "mount"])
        assert "ro" not in mount[mount.index("-o") + 1].split(",")


class TestBlockDeviceHelpers:
    """Tests for block device validation helpers."""

    def test_block_device_has_media_true(self):
        from labctl.sdwire.controller import _block_device_has_media

        with patch(
            "builtins.open",
            MagicMock(
                return_value=MagicMock(
                    __enter__=MagicMock(
                        return_value=MagicMock(
                            read=MagicMock(return_value="61071360\n"),
                            strip=MagicMock(return_value="61071360"),
                        )
                    ),
                    __exit__=MagicMock(return_value=False),
                )
            ),
        ):
            with patch("os.path.exists", return_value=True):
                assert _block_device_has_media("/dev/sdd") is True

    def test_block_device_has_media_zero(self):
        from labctl.sdwire.controller import _block_device_has_media

        with patch(
            "builtins.open",
            MagicMock(
                return_value=MagicMock(
                    __enter__=MagicMock(
                        return_value=MagicMock(
                            read=MagicMock(return_value="0\n"),
                            strip=MagicMock(return_value="0"),
                        )
                    ),
                    __exit__=MagicMock(return_value=False),
                )
            ),
        ):
            with patch("os.path.exists", return_value=True):
                assert _block_device_has_media("/dev/sdc") is False

    def test_block_device_has_media_missing(self):
        from labctl.sdwire.controller import _block_device_has_media

        assert _block_device_has_media(None) is False
        with patch("os.path.exists", return_value=False):
            assert _block_device_has_media("/dev/nonexistent") is False


class TestDiscoverSDWireDevices:
    """Tests for discover_sdwire_devices."""

    def test_discover_returns_sdwirec(self):
        """Test discover returns SDWireC (Realtek) devices."""
        from labctl.sdwire.controller import discover_sdwire_devices

        mock_dev = MagicMock()
        mock_dev.serial_string = "sdwirec_001"
        mock_dev.product_string = ""
        mock_dev.manufacturer_string = ""
        mock_dev.block_dev = "/dev/sdb"

        with patch("sdwire.backend.detect.get_sdwirec_devices", return_value=[]):
            with patch(
                "sdwire.backend.detect.get_sdwire_devices", return_value=[mock_dev]
            ):
                result = discover_sdwire_devices()

        assert len(result) == 1
        assert result[0]["serial_number"] == "sdwirec_001"
        assert result[0]["device_type"] == "sdwirec"

    def test_discover_returns_legacy_sdwire(self):
        """Test discover returns legacy SDWire (FTDI) devices."""
        from labctl.sdwire.controller import discover_sdwire_devices

        mock_dev = MagicMock()
        mock_dev.serial_string = "sd-wire_1"
        mock_dev.product_string = "sd-wire"
        mock_dev.manufacturer_string = "SRPOL"
        mock_dev.block_dev = "/dev/sdc"

        with patch(
            "sdwire.backend.detect.get_sdwirec_devices", return_value=[mock_dev]
        ):
            with patch("sdwire.backend.detect.get_sdwire_devices", return_value=[]):
                result = discover_sdwire_devices()

        assert len(result) == 1
        assert result[0]["serial_number"] == "sd-wire_1"
        assert result[0]["device_type"] == "sdwire"

    def test_discover_empty(self):
        """Test discover returns empty list when no devices connected."""
        from labctl.sdwire.controller import discover_sdwire_devices

        with patch("sdwire.backend.detect.get_sdwirec_devices", return_value=[]):
            with patch("sdwire.backend.detect.get_sdwire_devices", return_value=[]):
                result = discover_sdwire_devices()

        assert result == []

    def test_discover_both_types(self):
        """Test discover finds both SDWireC and legacy SDWire devices."""
        from labctl.sdwire.controller import discover_sdwire_devices

        mock_legacy = MagicMock()
        mock_legacy.serial_string = "sd-wire_1"
        mock_legacy.product_string = "sd-wire"
        mock_legacy.manufacturer_string = "SRPOL"
        mock_legacy.block_dev = "/dev/sdc"

        mock_sdwirec = MagicMock()
        mock_sdwirec.serial_string = "sdwirec_001"
        mock_sdwirec.product_string = ""
        mock_sdwirec.manufacturer_string = ""
        mock_sdwirec.block_dev = "/dev/sdd"

        with patch(
            "sdwire.backend.detect.get_sdwirec_devices", return_value=[mock_legacy]
        ):
            with patch(
                "sdwire.backend.detect.get_sdwire_devices", return_value=[mock_sdwirec]
            ):
                result = discover_sdwire_devices()

        assert len(result) == 2
        types = {d["device_type"] for d in result}
        assert types == {"sdwire", "sdwirec"}

    def test_discover_deduplicates(self):
        """Test discover deduplicates devices returned by both functions."""
        from labctl.sdwire.controller import discover_sdwire_devices

        mock_dev = MagicMock()
        mock_dev.serial_string = "sd-wire_1"
        mock_dev.product_string = "sd-wire"
        mock_dev.manufacturer_string = "SRPOL"
        mock_dev.block_dev = "/dev/sdc"

        mock_dup = MagicMock()
        mock_dup.serial_string = "sd-wire_1"
        mock_dup.product_string = "sd-wire"
        mock_dup.manufacturer_string = "SRPOL"
        mock_dup.block_dev = "/dev/sdc"

        with patch(
            "sdwire.backend.detect.get_sdwirec_devices", return_value=[mock_dev]
        ):
            with patch(
                "sdwire.backend.detect.get_sdwire_devices", return_value=[mock_dup]
            ):
                result = discover_sdwire_devices()

        assert len(result) == 1
        assert result[0]["device_type"] == "sdwire"

    def test_discover_skips_empty_serial(self):
        """Test that devices with empty serial numbers are skipped."""
        from labctl.sdwire.controller import discover_sdwire_devices

        mock_dev = MagicMock()
        mock_dev.serial_string = ""
        mock_dev.product_string = ""
        mock_dev.manufacturer_string = ""
        mock_dev.block_dev = None

        with patch("sdwire.backend.detect.get_sdwirec_devices", return_value=[]):
            with patch(
                "sdwire.backend.detect.get_sdwire_devices", return_value=[mock_dev]
            ):
                result = discover_sdwire_devices()

        assert result == []

    def test_failed_scan_is_reported(self):
        """A failed scan is skipped, and named when the caller asks."""
        from labctl.sdwire.controller import discover_sdwire_devices

        dev = MagicMock()
        dev.serial_string = "sd-wire_1"
        errors = []
        with patch("sdwire.backend.detect.get_sdwirec_devices", return_value=[dev]):
            with patch(
                "sdwire.backend.detect.get_sdwire_devices",
                side_effect=OSError("no USB access"),
            ):
                assert len(discover_sdwire_devices()) == 1
                assert len(discover_sdwire_devices(errors)) == 1

        assert errors == ["no USB access"]

    def test_require_connected_serial_names_a_failed_scan(self):
        """A miss after a failed scan isn't reported as "not connected"."""
        from labctl.sdwire.controller import (
            SDWireSerialError,
            require_connected_serial,
        )

        dev = MagicMock()
        dev.serial_string = "sd-wire_1"
        with patch("sdwire.backend.detect.get_sdwirec_devices", return_value=[dev]):
            with patch(
                "sdwire.backend.detect.get_sdwire_devices",
                side_effect=OSError("no USB access"),
            ):
                found = require_connected_serial("a", "sd-wire_1", "fix", "--force")
                with pytest.raises(
                    SDWireSerialError, match=r"no USB access.*Connected: sd-wire_1\."
                ):
                    require_connected_serial("a", "other", "fix", "--force")
                with pytest.raises(
                    SDWireSerialError, match=r"swapped.*no USB access.*mean: fix"
                ):
                    require_connected_serial("sd-wire_1", "other", "fix", "--force")

        assert found["device_type"] == "sdwire"

    def test_require_connected_serial_without_usb_backend(self, monkeypatch):
        """The library hides a failed USB enumeration as no devices."""
        from labctl.sdwire.controller import (
            SDWireSerialError,
            discover_sdwire_devices,
            require_connected_serial,
        )

        # A stand-in: pyusb comes with the sdwire extra, so not on 3.10/3.11.
        usb = types.ModuleType("usb")
        usb.core = types.ModuleType("usb.core")
        usb.core.find = MagicMock(side_effect=ValueError("No backend available"))
        monkeypatch.setitem(sys.modules, "usb", usb)
        monkeypatch.setitem(sys.modules, "usb.core", usb.core)

        assert discover_sdwire_devices() == []
        usb.core.find.assert_not_called()
        with pytest.raises(SDWireSerialError, match=r"failed \(No backend available\)"):
            require_connected_serial("a", "sd-wire_1", "fix", "--force")

    def test_require_connected_serial_without_pyusb(self, absent_packages):
        from labctl.sdwire.controller import (
            SDWireSerialError,
            require_connected_serial,
        )

        absent_packages("usb")
        with pytest.raises(
            SDWireSerialError, match=r"failed \(No module named 'usb'\)"
        ):
            require_connected_serial("a", "sd-wire_1", "fix", "--force")

    def test_require_connected_serial_with_an_unreadable_device(self):
        """A connected device whose serial can't be read may be the one."""
        from labctl.sdwire.controller import (
            SDWireSerialError,
            require_connected_serial,
        )

        dev = MagicMock()
        dev.serial_string = None
        with patch("sdwire.backend.detect.get_sdwirec_devices", return_value=[]):
            with patch("sdwire.backend.detect.get_sdwire_devices", return_value=[dev]):
                with pytest.raises(
                    SDWireSerialError, match="serial number can't be read"
                ):
                    require_connected_serial("a", "other", "fix", "--force")

    def test_require_connected_serial_without_package(self, absent_packages):
        from labctl.sdwire.controller import (
            SDWireSerialError,
            require_connected_serial,
        )

        absent_packages("sdwire")
        with pytest.raises(SDWireSerialError, match=r"\[sdwire\] extra.*--force"):
            require_connected_serial("a", "sd-wire_1", "fix", "--force")

    def test_discover_import_error(self, absent_packages):
        """discover_sdwire_devices raises a helpful error without sdwire."""
        from labctl.sdwire.controller import discover_sdwire_devices

        absent_packages("sdwire")
        with pytest.raises(RuntimeError, match=r"\[sdwire\] extra"):
            discover_sdwire_devices()

    def test_get_device_import_error(self, absent_packages):
        """SDWireController._get_device raises a helpful error without sdwire."""
        ctrl = SDWireController("any_serial")

        absent_packages("sdwire")
        with pytest.raises(RuntimeError, match=r"\[sdwire\] extra"):
            ctrl._get_device()


class TestValidation:
    """Tests for block device and image file validation."""

    def test_validate_block_device_zero_size(self):
        from labctl.sdwire.controller import _validate_block_device

        with patch(
            "builtins.open",
            MagicMock(
                return_value=MagicMock(
                    __enter__=MagicMock(
                        return_value=MagicMock(read=MagicMock(return_value="0\n"))
                    ),
                    __exit__=MagicMock(return_value=False),
                )
            ),
        ):
            with pytest.raises(RuntimeError, match="0 size"):
                _validate_block_device("/dev/sdb")

    def test_validate_block_device_too_large(self):
        from labctl.sdwire.controller import _validate_block_device

        # 512 GB in 512-byte sectors
        huge_sectors = str(512 * 1024 * 1024 * 1024 // 512)
        with patch(
            "builtins.open",
            MagicMock(
                return_value=MagicMock(
                    __enter__=MagicMock(
                        return_value=MagicMock(
                            read=MagicMock(return_value=huge_sectors + "\n")
                        )
                    ),
                    __exit__=MagicMock(return_value=False),
                )
            ),
        ):
            with pytest.raises(RuntimeError, match="too large"):
                _validate_block_device("/dev/sdb")

    def test_validate_block_device_mounted(self):
        from labctl.sdwire.controller import _validate_block_device

        # 32 GB in sectors
        sectors = str(32 * 1024 * 1024 * 1024 // 512)
        proc_mounts = "/dev/sdb1 /mnt/sd vfat rw 0 0\n"

        def mock_open(path, *args, **kwargs):
            m = MagicMock()
            if "/sys/block" in str(path):
                m.__enter__ = MagicMock(
                    return_value=MagicMock(read=MagicMock(return_value=sectors + "\n"))
                )
            else:  # /proc/mounts
                m.__enter__ = MagicMock(
                    return_value=MagicMock(
                        read=MagicMock(return_value=proc_mounts),
                        __iter__=MagicMock(return_value=iter(proc_mounts.splitlines())),
                    )
                )
            m.__exit__ = MagicMock(return_value=False)
            return m

        with patch("builtins.open", side_effect=mock_open):
            with pytest.raises(RuntimeError, match="mounted"):
                _validate_block_device("/dev/sdb")

    def test_validate_block_device_valid(self):
        from labctl.sdwire.controller import _validate_block_device

        # 32 GB, not mounted
        sectors = str(32 * 1024 * 1024 * 1024 // 512)

        def mock_open(path, *args, **kwargs):
            m = MagicMock()
            if "/sys/block" in str(path):
                m.__enter__ = MagicMock(
                    return_value=MagicMock(read=MagicMock(return_value=sectors + "\n"))
                )
            else:
                m.__enter__ = MagicMock(
                    return_value=MagicMock(
                        read=MagicMock(return_value=""),
                        __iter__=MagicMock(return_value=iter([])),
                    )
                )
            m.__exit__ = MagicMock(return_value=False)
            return m

        with patch("builtins.open", side_effect=mock_open):
            _validate_block_device("/dev/sdb")  # Should not raise

    def test_validate_image_file_not_found(self):
        from labctl.sdwire.controller import _validate_image_file

        with pytest.raises(RuntimeError, match="not found"):
            _validate_image_file("/nonexistent/image.img")

    def test_validate_image_file_unsupported_format(self, tmp_path):
        from labctl.sdwire.controller import _validate_image_file

        bad = tmp_path / "image.zip"
        bad.touch()
        with pytest.raises(RuntimeError, match="Unsupported"):
            _validate_image_file(str(bad))

    def test_validate_image_file_valid(self, tmp_path):
        from labctl.sdwire.controller import _validate_image_file

        for ext in [".img", ".img.xz", ".img.gz"]:
            f = tmp_path / f"test{ext}"
            f.touch()
            _validate_image_file(str(f))  # Should not raise


class TestReadAccess:
    """Tests for read-only SDWire operations."""

    def test_list_files_recursive(self, tmp_path):
        ctrl = SDWireController("test_serial")
        root = tmp_path / "mount"
        root.mkdir()
        (root / "config.txt").write_text("hello")
        subdir = root / "nested"
        subdir.mkdir()
        (subdir / "cmdline.txt").write_text("root=/dev/mmcblk0p2")

        @contextmanager
        def fake_mount(*args, **kwargs):
            from labctl.sdwire.controller import _MountedPartition

            yield _MountedPartition(str(root))

        with patch.object(ctrl, "host_mount", fake_mount):
            result = ctrl.list_files(partition=1, path="/", recursive=True)

        assert result["truncated"] is False
        assert result["_truncated"] is False
        paths = {entry["path"] for entry in result["entries"]}
        assert "/config.txt" in paths
        assert "/nested" in paths
        assert "/nested/cmdline.txt" in paths

    def test_list_files_truncates(self, tmp_path):
        ctrl = SDWireController("test_serial")
        root = tmp_path / "mount"
        root.mkdir()
        for idx in range(3):
            (root / f"file{idx}.txt").write_text("x")

        @contextmanager
        def fake_mount(*args, **kwargs):
            from labctl.sdwire.controller import _MountedPartition

            yield _MountedPartition(str(root))

        with patch.object(ctrl, "host_mount", fake_mount):
            result = ctrl.list_files(partition=1, max_entries=2)

        assert result["truncated"] is True
        assert result["_truncated"] is True
        assert len(result["entries"]) == 2

    def test_read_file_text(self, tmp_path):
        ctrl = SDWireController("test_serial")
        root = tmp_path / "mount"
        root.mkdir()
        file_path = root / "autoboot.txt"
        file_path.write_text("BOOT_UART=1\n")

        @contextmanager
        def fake_mount(*args, **kwargs):
            from labctl.sdwire.controller import _MountedPartition

            yield _MountedPartition(str(root))

        with patch.object(ctrl, "host_mount", fake_mount):
            result = ctrl.read_file(partition=1, path="/autoboot.txt")

        assert result["content"] == "BOOT_UART=1\n"
        assert result["encoding"] == "text"
        assert result["truncated"] is False
        assert result["size"] == len("BOOT_UART=1\n")

    def test_read_file_binary_requires_non_text_encoding(self, tmp_path):
        ctrl = SDWireController("test_serial")
        root = tmp_path / "mount"
        root.mkdir()
        (root / "kernel8.img").write_bytes(b"\xff\x00")

        @contextmanager
        def fake_mount(*args, **kwargs):
            from labctl.sdwire.controller import _MountedPartition

            yield _MountedPartition(str(root))

        with patch.object(ctrl, "host_mount", fake_mount):
            with pytest.raises(ValueError, match="binary_content"):
                ctrl.read_file(partition=1, path="/kernel8.img")

    def test_read_file_size_limit(self, tmp_path):
        ctrl = SDWireController("test_serial")
        root = tmp_path / "mount"
        root.mkdir()
        (root / "large.bin").write_bytes(b"123456")

        @contextmanager
        def fake_mount(*args, **kwargs):
            from labctl.sdwire.controller import _MountedPartition

            yield _MountedPartition(str(root))

        with patch.object(ctrl, "host_mount", fake_mount):
            with pytest.raises(ValueError, match="File exceeds max_bytes") as e:
                ctrl.read_file(partition=1, path="/large.bin", max_bytes=4)
        assert e.value.code == "size_limit_exceeded"

    def test_read_file_rejects_symlink(self, tmp_path):
        ctrl = SDWireController("test_serial")
        root = tmp_path / "mount"
        root.mkdir()
        (root / "target.txt").write_text("secret")
        (root / "link.txt").symlink_to(root / "target.txt")

        @contextmanager
        def fake_mount(*args, **kwargs):
            from labctl.sdwire.controller import _MountedPartition

            yield _MountedPartition(str(root))

        with patch.object(ctrl, "host_mount", fake_mount):
            with pytest.raises(RuntimeError, match="symlink"):
                ctrl.read_file(partition=1, path="/link.txt", encoding="base64")

    def test_list_files_permission_denied(self, tmp_path):
        ctrl = SDWireController("test_serial")
        root = tmp_path / "mount"
        root.mkdir()

        @contextmanager
        def fake_mount(*args, **kwargs):
            from labctl.sdwire.controller import _MountedPartition

            yield _MountedPartition(str(root))

        with patch.object(ctrl, "host_mount", fake_mount):
            with patch("os.scandir", side_effect=PermissionError("denied")):
                with pytest.raises(PermissionError, match="/"):
                    ctrl.list_files(partition=1, path="/")

    def test_read_file_permission_denied(self, tmp_path):
        ctrl = SDWireController("test_serial")
        root = tmp_path / "mount"
        root.mkdir()
        (root / "shadow").write_text("x")

        @contextmanager
        def fake_mount(*args, **kwargs):
            from labctl.sdwire.controller import _MountedPartition

            yield _MountedPartition(str(root))

        with patch.object(ctrl, "host_mount", fake_mount):
            with patch("builtins.open", side_effect=PermissionError("denied")):
                with pytest.raises(PermissionError, match="/shadow"):
                    ctrl.read_file(partition=1, path="/shadow")

    def test_resolve_path_rejects_leaf_symlink_to_outside(self, tmp_path):
        from labctl.sdwire.controller import _MountedPartition

        root = tmp_path / "mount"
        root.mkdir()
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "host.txt").write_text("host")
        (root / "linkdir").symlink_to(outside)

        mount = _MountedPartition(str(root))
        with pytest.raises(RuntimeError, match="escapes partition|target escapes"):
            mount.resolve_path("/linkdir")

    def test_parse_parted_output_free_regions(self):
        from labctl.sdwire.controller import _parse_parted_output

        output = """BYT;
/dev/sdb:1024MiB:scsi:512:512:msdos:Test Disk:;
1:0.02MiB:1.00MiB:0.98MiB:free;
1:1.00MiB:257.00MiB:256.00MiB:fat32:BOOT:lba;
2:257.00MiB:1023.00MiB:766.00MiB:ext4:rootfs:;
3:1023.00MiB:1024.00MiB:1.00MiB:free;
"""

        blkid_outputs = {
            "/dev/sdb": "PTTYPE=msdos\n",
            "/dev/sdb1": "PARTUUID=abcd-01\nUUID=54D4-4272\nLABEL=BOOT\n",
            "/dev/sdb2": "PARTUUID=abcd-02\nUUID=root-uuid\nLABEL=rootfs\n",
        }

        def fake_run(cmd, check=False, capture_output=True, text=True):
            mock = MagicMock()
            mock.stdout = blkid_outputs.get(cmd[-1], "")
            return mock

        with patch("labctl.sdwire.controller.subprocess.run", side_effect=fake_run):
            with patch("labctl.sdwire.controller._is_mounted", return_value=False):
                result = _parse_parted_output("/dev/sdb", output)

        assert result["disklabel_type"] == "msdos"
        assert len(result["partitions"]) == 2
        assert result["partitions"][0]["num"] == 1
        assert result["partitions"][0]["flags"] == ["lba"]
        assert result["partitions"][1]["num"] == 2
        assert result["partitions"][1]["flags"] == []
        assert result["free_space_regions"] == [
            {"start_mib": 0.02, "end_mib": 1.0, "size_mib": 0.98},
            {"start_mib": 1023.0, "end_mib": 1024.0, "size_mib": 1.0},
        ]

    def test_get_disk_info_reports_missing_parted(self):
        ctrl = SDWireController("test_serial")

        with patch.object(ctrl, "get_block_device", return_value="/dev/sdb"):
            with patch(
                "labctl.sdwire.controller.subprocess.run",
                side_effect=FileNotFoundError("parted"),
            ):
                with pytest.raises(
                    RuntimeError, match="Failed to read partition table"
                ):
                    ctrl.get_disk_info()


class TestRangeReadAndHash:
    """read_file offset/length and hash_file (#78)."""

    @pytest.fixture
    def card(self, tmp_path):
        """A controller whose partition is tmp_path/mount; yields (ctrl, root)."""
        from labctl.sdwire.controller import _MountedPartition

        ctrl = SDWireController("test_serial")
        root = tmp_path / "mount"
        root.mkdir()

        @contextmanager
        def fake_mount(*args, **kwargs):
            yield _MountedPartition(str(root))

        with patch.object(ctrl, "host_mount", fake_mount):
            yield ctrl, root

    def test_range_read(self, card):
        ctrl, root = card
        (root / "f.bin").write_bytes(b"0123456789")

        result = ctrl.read_file(partition=1, path="/f.bin", offset=2, length=3)

        assert result["content"] == "234"
        assert result["offset"] == 2
        assert result["bytes_read"] == 3
        assert result["size"] == 10  # the whole file's
        assert result["truncated"] is True

    def test_range_in_file_bigger_than_max_bytes(self, card):
        # Only what's returned counts against max_bytes, not the file size.
        ctrl, root = card
        (root / "f.bin").write_bytes(b"x" * 100)

        result = ctrl.read_file(
            partition=1, path="/f.bin", max_bytes=10, offset=95, length=10
        )

        assert result["content"] == "xxxxx"
        assert result["bytes_read"] == 5
        assert result["truncated"] is False

    def test_rest_of_file_from_offset(self, card):
        ctrl, root = card
        (root / "f.bin").write_bytes(b"0123456789")

        result = ctrl.read_file(partition=1, path="/f.bin", max_bytes=4, offset=6)

        assert result["content"] == "6789"
        assert result["truncated"] is False

    def test_rest_of_file_over_max_bytes_refused(self, card):
        ctrl, root = card
        (root / "f.bin").write_bytes(b"0123456789")

        with pytest.raises(ValueError, match=r"offset 5 exceeds max_bytes \(5 > 4\)"):
            ctrl.read_file(partition=1, path="/f.bin", max_bytes=4, offset=5)

    def test_growth_after_stat_counts_from_offset(self, card):
        # The file grew between the stat and the read: the message counts
        # the bytes from the offset, not the offset plus them, and gives
        # the size as read, not max_bytes + 1 (#79 review 7).
        ctrl, root = card
        (root / "f.bin").write_bytes(b"0123")  # 4 at stat time
        real_open = ctrl._open_regular_file

        def open_then_grow(mount, path):
            opened = real_open(mount, path)
            (root / "f.bin").write_bytes(b"x" * 100)
            return opened

        with patch.object(ctrl, "_open_regular_file", open_then_grow):
            with pytest.raises(
                ValueError,
                match=(
                    r"offset 2 exceeds max_bytes \(98 > 4\) "
                    r"\(it grew while being read\)"
                ),
            ):
                ctrl.read_file(partition=1, path="/f.bin", max_bytes=4, offset=2)

    def test_growth_that_still_fits_is_read(self, card):
        ctrl, root = card
        (root / "f.bin").write_bytes(b"0123")
        real_open = ctrl._open_regular_file

        def open_then_grow(mount, path):
            opened = real_open(mount, path)
            (root / "f.bin").write_bytes(b"0123456")
            return opened

        with patch.object(ctrl, "_open_regular_file", open_then_grow):
            result = ctrl.read_file(partition=1, path="/f.bin", max_bytes=10)

        assert result["content"] == "0123456"
        assert result["bytes_read"] == 7

    @pytest.mark.parametrize("length", [None, 1 << 62])
    def test_huge_max_bytes_reads_only_the_file(self, card, length):
        # read() allocates what it is asked for: a huge max_bytes or
        # length from the CLI must not reach it (#79 review 3).
        ctrl, root = card
        (root / "f.bin").write_bytes(b"abc")

        result = ctrl.read_file(
            partition=1, path="/f.bin", max_bytes=1 << 62, length=length
        )

        assert result["content"] == "abc"
        assert result["truncated"] is False

    def test_shrink_after_stat_is_not_truncated(self, card):
        # The file shrank between the stat and the read: everything left
        # came back, so truncated is false and size is the file's now
        # (#79 review 4).
        ctrl, root = card
        (root / "f.bin").write_bytes(b"0123456789")
        real_open = ctrl._open_regular_file

        def open_then_shrink(mount, path):
            opened = real_open(mount, path)
            (root / "f.bin").write_bytes(b"0123")
            return opened

        with patch.object(ctrl, "_open_regular_file", open_then_shrink):
            result = ctrl.read_file(partition=1, path="/f.bin", max_bytes=100)

        assert result["content"] == "0123"
        assert result["truncated"] is False
        assert result["size"] == 4

    def test_range_before_the_end_is_truncated(self, card):
        ctrl, root = card
        (root / "f.bin").write_bytes(b"0123456789")

        part = ctrl.read_file(partition=1, path="/f.bin", offset=2, length=3)
        last = ctrl.read_file(partition=1, path="/f.bin", offset=7, length=3)

        assert (part["content"], part["truncated"]) == ("234", True)
        assert (last["content"], last["truncated"]) == ("789", False)

    def test_length_over_max_bytes_refused(self, card):
        ctrl, root = card
        (root / "f.bin").write_bytes(b"0123456789")

        from labctl.sdwire.controller import SDWireArgumentError

        with pytest.raises(SDWireArgumentError, match="length exceeds max_bytes") as e:
            ctrl.read_file(partition=1, path="/f.bin", max_bytes=4, length=5)
        assert e.value.code == "size_limit_exceeded"

    def test_whole_file_read_unchanged(self, card):
        ctrl, root = card
        (root / "f.txt").write_text("abc")

        result = ctrl.read_file(partition=1, path="/f.txt")

        assert result["content"] == "abc"
        assert result["offset"] == 0
        assert result["bytes_read"] == 3
        assert result["truncated"] is False

    def test_offset_at_end_is_empty(self, card):
        ctrl, root = card
        (root / "f.bin").write_bytes(b"abc")

        result = ctrl.read_file(partition=1, path="/f.bin", offset=3)

        assert result["content"] == ""
        assert result["bytes_read"] == 0
        assert result["truncated"] is False

    @pytest.mark.parametrize("method", ["read_file", "hash_file"])
    def test_offset_past_end_refused(self, card, method):
        from labctl.sdwire.controller import SDWireArgumentError

        ctrl, root = card
        (root / "f.bin").write_bytes(b"abc")

        with pytest.raises(SDWireArgumentError) as e:
            getattr(ctrl, method)(partition=1, path="/f.bin", offset=4)
        assert e.value.code == "offset_out_of_range"

    @pytest.mark.parametrize(
        "kwargs",
        [{"offset": -1}, {"length": -1}, {"max_bytes": 0}, {"encoding": "utf16"}],
    )
    def test_bad_read_arguments(self, card, kwargs):
        from labctl.sdwire.controller import SDWireArgumentError

        ctrl, root = card
        (root / "f.bin").write_bytes(b"abc")

        with pytest.raises(SDWireArgumentError) as e:
            ctrl.read_file(partition=1, path="/f.bin", **kwargs)
        assert e.value.code == "invalid_argument"

    def test_range_inside_utf8_character_is_binary(self, card):
        ctrl, root = card
        (root / "f.txt").write_text("é", encoding="utf-8")  # 2 bytes

        with pytest.raises(ValueError, match="binary_content"):
            ctrl.read_file(partition=1, path="/f.txt", length=1)

    @pytest.mark.parametrize("algorithm", ["sha256", "sha1", "sha512", "md5"])
    def test_hash_whole_file(self, card, algorithm):
        import hashlib

        ctrl, root = card
        data = bytes(range(256)) * 10
        (root / "f.bin").write_bytes(data)

        result = ctrl.hash_file(partition=1, path="/f.bin", algorithm=algorithm)

        assert result["digest"] == hashlib.new(algorithm, data).hexdigest()
        assert result["algorithm"] == algorithm
        assert result["bytes_hashed"] == len(data)
        assert result["offset"] == 0
        assert result["size"] == len(data)

    def test_hash_crc32(self, card):
        import zlib

        ctrl, root = card
        data = b"\x00\x01"
        (root / "f.bin").write_bytes(data)

        result = ctrl.hash_file(partition=1, path="/f.bin", algorithm="crc32")

        assert result["digest"] == format(zlib.crc32(data), "08x")
        assert len(result["digest"]) == 8

    def test_hash_range_spanning_chunks(self, card):
        # Several read chunks, so the loop and the range end both count.
        import hashlib

        from labctl.sdwire import controller

        ctrl, root = card
        data = bytes(range(256)) * 20
        (root / "f.bin").write_bytes(data)

        with patch.object(controller, "_HASH_CHUNK", 1000):
            result = ctrl.hash_file(partition=1, path="/f.bin", offset=7, length=3001)

        assert result["digest"] == hashlib.sha256(data[7:3008]).hexdigest()
        assert result["bytes_hashed"] == 3001

    def test_range_of_growing_file_reads_up_to_length(self, card):
        # Grew between the stat and the read: the range isn't cut at the
        # old end (#79 review 6).
        ctrl, root = card
        target = root / "f.log"
        target.write_bytes(b"a" * 10)
        real_open = open

        def open_after_growth(path, *args, **kwargs):
            if str(path).endswith("f.log"):
                with real_open(path, "ab") as f:
                    f.write(b"b" * 10)
            return real_open(path, *args, **kwargs)

        with patch("builtins.open", open_after_growth):
            result = ctrl.read_file(
                partition=1, path="/f.log", encoding="text", offset=10, length=8
            )

        assert result["content"] == "b" * 8
        assert result["bytes_read"] == 8
        assert result["truncated"] is True
        assert result["size"] == 20

    def test_hash_unchanged_file_not_flagged(self, card):
        ctrl, root = card
        (root / "f.bin").write_bytes(b"abcdef")

        result = ctrl.hash_file(partition=1, path="/f.bin")

        assert result["changed"] is False

    @pytest.mark.parametrize("algorithm", ["sha256", "crc32"])
    def test_hash_flags_file_that_grows_while_hashed(self, card, algorithm):
        # The metadata is the file's after hashing, and "changed" says it
        # moved under the hash (#79 review 5).
        import zlib

        from labctl.sdwire import controller

        ctrl, root = card
        target = root / "f.bin"
        target.write_bytes(b"a" * 3000)
        real_crc32 = zlib.crc32
        real_new_hasher = controller._new_hasher

        def grow():
            with open(target, "ab") as f:
                f.write(b"b" * 500)

        class GrowingHasher:
            def __init__(self, inner):
                self.inner = inner

            def update(self, chunk):
                grow()
                self.inner.update(chunk)

            def hexdigest(self):
                return self.inner.hexdigest()

        def crc32(chunk, value=0):
            grow()
            return real_crc32(chunk, value)

        with (
            patch.object(controller, "_HASH_CHUNK", 1000),
            patch.object(
                controller,
                "_new_hasher",
                lambda a: (None if a == "crc32" else GrowingHasher(real_new_hasher(a))),
            ),
            patch.object(zlib, "crc32", crc32),
        ):
            result = ctrl.hash_file(partition=1, path="/f.bin", algorithm=algorithm)

        assert result["bytes_hashed"] == 3000
        assert result["changed"] is True
        assert result["size"] == 3000 + 3 * 500

    def test_hash_length_past_end_hashes_to_end(self, card):
        import hashlib

        ctrl, root = card
        (root / "f.bin").write_bytes(b"abcdef")

        result = ctrl.hash_file(partition=1, path="/f.bin", offset=4, length=100)

        assert result["digest"] == hashlib.sha256(b"ef").hexdigest()
        assert result["bytes_hashed"] == 2

    def test_hash_unknown_algorithm(self, card):
        from labctl.sdwire.controller import SDWireArgumentError

        ctrl, root = card
        (root / "f.bin").write_bytes(b"abc")

        with pytest.raises(SDWireArgumentError, match="algorithm"):
            ctrl.hash_file(partition=1, path="/f.bin", algorithm="sha3")

    def test_hash_algorithm_blocked_by_host(self, card):
        # e.g. md5 on a FIPS-mode host whose Python refuses it
        from labctl.sdwire.controller import SDWireArgumentError, validate_hash_args

        with patch("hashlib.new", side_effect=ValueError("unsupported hash type")):
            with pytest.raises(SDWireArgumentError) as e:
                validate_hash_args("md5")
        assert e.value.code == "algorithm_unavailable"
        assert "sha256" in str(e.value)

    def test_md5_is_not_a_security_use(self, card):
        import hashlib

        ctrl, root = card
        (root / "f.bin").write_bytes(b"abc")

        with patch("hashlib.new", wraps=hashlib.new) as new:
            ctrl.hash_file(partition=1, path="/f.bin", algorithm="md5")
        assert new.call_args.kwargs == {"usedforsecurity": False}

    def test_hash_rejects_symlink_directory_and_missing(self, card):
        from labctl.sdwire.controller import SDWireSymlinkError

        ctrl, root = card
        (root / "target").write_bytes(b"abc")
        (root / "link").symlink_to(root / "target")
        (root / "dir").mkdir()

        with pytest.raises(SDWireSymlinkError):
            ctrl.hash_file(partition=1, path="/link")
        with pytest.raises(IsADirectoryError):
            ctrl.hash_file(partition=1, path="/dir")
        with pytest.raises(FileNotFoundError):
            ctrl.hash_file(partition=1, path="/missing")


class TestSharedSDWireEchoes:
    """What the controller does to the card is also recorded on the other
    boards assigned the SDWire (audit.Target.run_shared, #57), once the
    mux or card was touched; a refusal before that records nothing on
    them."""

    @pytest.fixture
    def manager(self, tmp_path):
        from labctl.core.database import get_database
        from labctl.core.manager import ResourceManager

        m = ResourceManager(get_database(tmp_path / "lab.db"))
        sw = m.create_sdwire_device(name="sw", serial_number="sn")
        for name in ("pi-1", "pi-2"):
            m.assign_sdwire(m.create_sbc(name=name).id, sw.id)
        m.create_sbc(name="pi-3")  # on no SDWire
        return m

    @staticmethod
    def _rows(manager, action):
        rows = manager.db.execute(
            "SELECT entity_name, result, details FROM audit_log"
            " WHERE action = ? ORDER BY id",
            (action,),
        )
        return [
            (r["entity_name"], r["result"], json.loads(r["details"] or "{}"))
            for r in rows
        ]

    def _ctrl(self, manager):
        return SDWireController(
            "sn", sbc=manager.get_sbc_by_name("pi-2"), db=manager.db
        )

    def test_switch_recorded_on_the_sharer(self, manager):
        pi2 = manager.get_sbc_by_name("pi-2")
        with patch.object(SDWireController, "_get_device", return_value=MagicMock()):
            self._ctrl(manager).switch_to_host()
        assert self._rows(manager, "sdwire_to_host") == [
            ("pi-2", "ok", {}),
            ("pi-1", "ok", {"via": "pi-2", "via_id": pi2.id}),
        ]

    def test_switch_refused_before_the_mux_records_nothing_on_sharers(self, manager):
        with patch.object(
            SDWireController, "_get_device", side_effect=RuntimeError("gone")
        ):
            with pytest.raises(RuntimeError):
                self._ctrl(manager).switch_to_dut()
        assert [r[:2] for r in self._rows(manager, "sdwire_to_dut")] == [
            ("pi-2", "error")
        ]

    def test_switch_failure_after_touching_is_an_error_on_sharers(self, manager):
        device = MagicMock()
        device.switch_dut.side_effect = OSError("usb reset")
        with patch.object(SDWireController, "_get_device", return_value=device):
            with pytest.raises(OSError, match="usb reset"):
                self._ctrl(manager).switch_to_dut()
        assert [r[:2] for r in self._rows(manager, "sdwire_to_dut")] == [
            ("pi-2", "error"),
            ("pi-1", "error"),
        ]
        assert self._rows(manager, "sdwire_to_dut")[1][2]["error"] == "usb reset"

    def test_flash_recorded_on_the_sharer_without_the_summary(self, manager):
        def fake(*args, **kwargs):  # (image, bs, timeout, name, fd, touching)
            args[-1]()
            return {"bytes_written": 42}

        with patch.object(SDWireController, "_flash_image", side_effect=fake):
            self._ctrl(manager).flash_image("/img/os.img")
        rows = self._rows(manager, "flash_image")
        assert [r[:2] for r in rows] == [("pi-2", "ok"), ("pi-1", "ok")]
        assert rows[0][2] == {"bytes_written": 42, "image": "os.img"}
        assert rows[1][2]["image"] == "os.img"
        assert "bytes_written" not in rows[1][2]

    def test_flash_records_the_file_identity(self, manager, tmp_path):
        """The flashed file's identity (images.file_id), from the open
        descriptor when there is one, so custody can match an upload."""
        from labctl.core.images import file_id

        image = tmp_path / "os.img"
        image.write_bytes(b"x" * 16)

        def fake(*args, **kwargs):
            args[-1]()
            return {"bytes_written": 16}

        with patch.object(SDWireController, "_flash_image", side_effect=fake):
            self._ctrl(manager).flash_image(str(image))
            fd = os.open(image, os.O_RDONLY)
            try:
                self._ctrl(manager).flash_image("/elsewhere/os.img", image_fd=fd)
            finally:
                os.close(fd)
        expected = file_id(os.stat(image))
        rows = [r for r in self._rows(manager, "flash_image") if r[0] == "pi-2"]
        assert [r[2]["file_id"] for r in rows] == [expected, expected]

    def test_flash_refused_before_the_card_records_nothing_on_sharers(self, manager):
        """The real _flash_image: no block device, so dd never ran."""
        with patch.object(SDWireController, "get_block_device", return_value=None):
            with pytest.raises(RuntimeError, match="block device"):
                self._ctrl(manager).flash_image("/img/os.img")
        assert [r[:2] for r in self._rows(manager, "flash_image")] == [
            ("pi-2", "error")
        ]

    def test_flash_interrupted_after_touching_is_interrupted_on_sharers(self, manager):
        def fake(*args, **kwargs):
            args[-1]()
            raise KeyboardInterrupt

        with patch.object(SDWireController, "_flash_image", side_effect=fake):
            with pytest.raises(KeyboardInterrupt):
                self._ctrl(manager).flash_image("/img/os.img")
        assert [r[:2] for r in self._rows(manager, "flash_image")] == [
            ("pi-2", "interrupted"),
            ("pi-1", "interrupted"),
        ]

    def test_update_refused_before_mounting_records_nothing_on_sharers(self, manager):
        with patch.object(SDWireController, "get_block_device", return_value="/dev/z"):
            with patch.object(
                SDWireController, "host_mount", side_effect=RuntimeError("no mount")
            ):
                with pytest.raises(RuntimeError):
                    self._ctrl(manager).update_files(1, [])
        assert [r[:2] for r in self._rows(manager, "sdwire_update")] == [
            ("pi-2", "error")
        ]

    def test_update_recorded_on_the_sharer_once_mounted(self, manager):
        @contextmanager
        def mounted(*args, **kwargs):
            yield MagicMock()

        with (
            patch.object(SDWireController, "get_block_device", return_value="/dev/z"),
            patch.object(SDWireController, "host_mount", side_effect=mounted),
            patch("labctl.sdwire.controller.subprocess.run"),
        ):
            self._ctrl(manager).update_files(1, [])
        assert [r[:2] for r in self._rows(manager, "sdwire_update")] == [
            ("pi-2", "ok"),
            ("pi-1", "ok"),
        ]


# -- /code-review round 2 (#71) ------------------------------------------------


class TestHostMountUmountOutcome:
    """host_mount's bounded umount: its bound grows with what was copied,
    and a cut-short umount doesn't hide why the body failed."""

    def _ctrl(self):
        ctrl = SDWireController("sdw-x")
        ctrl.get_block_device = MagicMock(return_value="/dev/sdz")
        return ctrl

    def _patches(self, umount_effect=None):
        from contextlib import ExitStack

        stack = ExitStack()
        stack.enter_context(
            patch("labctl.sdwire.controller._block_device_has_media", return_value=True)
        )
        stack.enter_context(patch("labctl.sdwire.controller._validate_block_device"))
        stack.enter_context(patch("labctl.sdwire.controller.subprocess.run"))
        stack.enter_context(
            patch("labctl.sdwire.controller.os.path.exists", return_value=True)
        )
        run = stack.enter_context(
            patch(
                "labctl.sdwire.writer.run_root_bounded",
                side_effect=umount_effect,
                return_value=subprocess.CompletedProcess([], 0, "", ""),
            )
        )
        return stack, run

    def test_body_error_kept_with_the_umount_outcome(self):
        from labctl.sdwire.writer import TIMED_OUT, CardWriteError

        cut = CardWriteError(
            "umount of /dev/sdz1 didn't finish in 120s; it was stopped", kind=TIMED_OUT
        )
        stack, _ = self._patches(cut)
        with stack, pytest.raises(CardWriteError) as info:
            with self._ctrl().host_mount(1):
                raise RuntimeError("Rename failed: 'b' already exists on partition")
        assert "Rename failed: 'b' already exists" in str(info.value)
        assert "then umount of /dev/sdz1 didn't finish" in str(info.value)
        assert info.value.writer_stopped

    def test_ctrl_c_in_the_body_carries_the_umount_outcome(self):
        from labctl.sdwire.writer import TIMED_OUT, CardWriteError

        cut = CardWriteError("umount stopped", kind=TIMED_OUT)
        stack, _ = self._patches(cut)
        with stack, pytest.raises(KeyboardInterrupt) as info:
            with self._ctrl().host_mount(1):
                raise KeyboardInterrupt
        assert info.value.card_write_error is cut

    def test_umount_bound_grows_with_the_bytes_copied(self):
        from labctl.sdwire import writer

        stack, run = self._patches()
        with stack:
            with self._ctrl().host_mount(1, mode="rw") as mount:
                mount.copied_bytes = 2000 * 1024 * 1024
        assert run.call_args.kwargs["timeout"] == writer.SYNC_TIMEOUT_SECONDS + 2000


class TestLeftoverReviewFixes:
    """The rest of the last /code-review of #71."""

    def test_failed_umount_keeps_the_card_on_the_host(self):
        """A umount that exits non-zero (EBUSY) leaves the partition
        mounted: a CardWriteError, so callers don't switch the card."""
        from labctl.sdwire.writer import FAILED

        stack, _ = TestHostMountUmountOutcome()._patches(
            [subprocess.CompletedProcess([], 32, "", "umount: target is busy.")]
        )
        with stack, pytest.raises(CardWriteError) as info:
            with TestHostMountUmountOutcome()._ctrl().host_mount(1):
                pass
        assert info.value.kind == FAILED and info.value.writer_stopped
        assert "umount of /dev/sdz1 failed: umount: target is busy." in str(info.value)
        assert "still mounted" in str(info.value)

    def test_switch_to_dut_refused_while_a_partition_is_mounted(
        self, tmp_path, monkeypatch
    ):
        """Another labctl process's unmount didn't finish: don't hand the
        card to the board under a mounted filesystem."""
        from labctl.sdwire import writer

        mounts = tmp_path / "mounts"
        mounts.write_text("/dev/sdz1 /tmp/labctl-sdwire-q vfat rw 0 0\n")
        monkeypatch.setattr(writer, "MOUNTS_FILE", str(mounts))
        device = MagicMock(block_dev="/dev/sdz")
        ctrl = SDWireController("sdw-m")
        with patch.object(ctrl, "_get_device", return_value=device):
            with pytest.raises(writer.CardWriteError, match="still mounted at"):
                ctrl.switch_to_dut()
            device.switch_dut.assert_not_called()
            mounts.write_text("")
            ctrl.switch_to_dut()
        device.switch_dut.assert_called_once()

    def test_partprobe_is_bounded_and_non_interactive(self, root_bounded):
        """The post-flash partprobe goes through run_root_bounded (no
        SIGKILL to sudo on a timeout), as `sudo -n`."""
        import inspect

        from labctl import cli, mcp_server

        for module in (cli, mcp_server):
            src = inspect.getsource(module)
            assert '["sudo", "-n", "partprobe", block_dev]' in src
            assert '["sudo", "partprobe"' not in src


def test_parent_disk():
    from labctl.sdwire.controller import _parent_disk

    assert _parent_disk("/dev/sda1") == "/dev/sda"
    assert _parent_disk("/dev/sdb12") == "/dev/sdb"
    assert _parent_disk("/dev/mmcblk0p1") == "/dev/mmcblk0"
    assert _parent_disk("/dev/nvme0n1p2") == "/dev/nvme0n1"


def test_unstopped_fs_probe_marks_the_whole_card_busy(monkeypatch):
    """The filesystem probe (dd if=/dev/sdz1) that can't be confirmed
    stopped marks /dev/sdz, the key the busy checks look up."""
    from labctl.sdwire import controller, writer

    seen = {}

    def run(argv, **kwargs):
        seen.update(kwargs)
        raise writer.CardWriteError("probe stuck", kind=writer.TIMED_OUT)

    monkeypatch.setattr(writer, "run_root_bounded", run)
    assert controller._fs_by_magic("/dev/sdz1") is None
    assert seen["busy_keys"] == ("/dev/sdz",)


def test_flush_bound_counts_a_file_copied_into_a_directory(tmp_path, monkeypatch):
    """`-c big.img:/`: copy2 writes dest/big.img; the umount/sync bound
    counts that file's size, not the directory's."""
    from contextlib import contextmanager

    from labctl.sdwire import writer

    part = tmp_path / "part"
    part.mkdir()
    big = tmp_path / "big.img"
    big.write_bytes(b"x" * (3 * 1024 * 1024))
    mount = MagicMock(copied_bytes=0)
    mount.resolve_path.side_effect = lambda rel: str(part / rel.lstrip("/"))

    @contextmanager
    def host_mount(*a, **kw):
        yield mount

    timeouts = []

    def run(argv, **kwargs):
        timeouts.append(kwargs["timeout"])
        return subprocess.CompletedProcess(argv, 0, "", "")

    ctrl = SDWireController("sdw-c")
    monkeypatch.setattr(ctrl, "get_block_device", lambda: "/dev/sdz")
    monkeypatch.setattr(ctrl, "host_mount", host_mount)
    monkeypatch.setattr(writer, "run_root_bounded", run)
    ctrl._update_files(1, [(str(big), "/")])
    assert (part / "big.img").stat().st_size == 3 * 1024 * 1024
    assert timeouts == [writer.SYNC_TIMEOUT_SECONDS + 3]
    assert mount.copied_bytes == 3 * 1024 * 1024


def test_refuse_if_busy_also_refuses_a_left_mount(tmp_path, monkeypatch):
    """The check before power-off covers a partition labctl left mounted,
    so flashing such a card changes nothing (not powered off, then
    refused)."""
    from labctl.sdwire import writer
    from labctl.sdwire.power_guard import refuse_busy_card

    mounts = tmp_path / "mounts"
    mounts.write_text("/dev/sdz1 /tmp/labctl-sdwire-l vfat rw 0 0\n")
    monkeypatch.setattr(writer, "MOUNTS_FILE", str(mounts))
    ctrl = SDWireController("sdw-l")
    monkeypatch.setattr(ctrl, "_get_device", lambda: MagicMock(block_dev="/dev/sdz"))
    with pytest.raises(RuntimeError, match="still mounted at .*; nothing changed"):
        refuse_busy_card(ctrl)


def test_a_read_mounts_while_another_read_unmounts(monkeypatch):
    """host_mount isn't refused by another read's umount still within its
    bound (reads of one card may overlap)."""
    from labctl.sdwire import writer

    ctrl = SDWireController("sdw-o")
    event = threading.Event()
    writer._reserve(
        ("sdw-o", "/dev/sdo"), "umount of /dev/sdo1", event, exclusive=False
    )
    try:
        ctrl._refuse_if_busy("/dev/sdo", lasting_only=True)  # no raise
        with pytest.raises(writer.CardBusyError):
            ctrl._refuse_if_busy("/dev/sdo")  # a switch: refused
    finally:
        event.set()
        writer._clear_busy(("sdw-o", "/dev/sdo"), event)


def test_host_mount_holds_the_card_while_mounted():
    """While a partition is mounted a write's reservation is refused (and
    a switch); the hold ends with the mount."""
    from labctl.sdwire import writer

    helper = TestHostMountUmountOutcome()
    stack, _ = helper._patches()
    ctrl = helper._ctrl()
    with stack:
        with ctrl.host_mount(1):
            assert writer.busy_reason("sdw-x", "/dev/sdz") is not None
            with pytest.raises(writer.CardBusyError, match="a read of /dev/sdz"):
                writer._reserve(("/dev/sdz",), "dd", threading.Event())
            # another read may still mount
            assert writer.busy_reason("sdw-x", "/dev/sdz", lasting_only=True) is None
        assert writer.busy_reason("sdw-x", "/dev/sdz") is None
