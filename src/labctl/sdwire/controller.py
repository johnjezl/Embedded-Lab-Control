"""
SDWire controller for switching SD cards between DUT and host.

Wraps the sdwire Python library to control SDWire devices.

Supported device types:
  - sdwirec: SDWireC (Realtek-based, VID 0BDA:0316) — newer, faster
  - sdwire:  Legacy SDWire (FTDI-based, VID 04E8:6001)
"""

import logging
import os
import re
import shutil
import stat
import subprocess
import tempfile
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Callable, Optional

from labctl.extras import BrokenExtraError, MissingExtraError, is_missing
from labctl.sdwire import writer as card_writer

logger = logging.getLogger(__name__)


def _image_file_id(image_path: str, image_fd: Optional[int]) -> Optional[str]:
    """The flashed file's identity (labctl.core.images.file_id), so custody
    can tell an uploaded image (whose record carries the same identity)
    from another file of the same name; None if it can't be read."""
    from labctl.core.images import file_id

    try:
        st = os.fstat(image_fd) if image_fd is not None else os.stat(image_path)
    except (OSError, TypeError, ValueError):
        return None
    return file_id(st)


class SDWireSymlinkError(RuntimeError):
    """Raised when a read operation encounters a symlink."""

    def __init__(self, path: str, target: str):
        super().__init__(f"Refusing to read symlink: {path}")
        self.path = path
        self.target = target


class SDWireArgumentError(ValueError):
    """A read or hash request the file can't satisfy (bad offset, length,
    encoding or algorithm). ``code`` is the error name the front ends
    report: ``invalid_argument``, ``offset_out_of_range``,
    ``size_limit_exceeded`` (more than max_bytes to return) or
    ``algorithm_unavailable`` (the host's Python can't compute it, e.g.
    md5 in FIPS mode)."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


# sdwire hash / sdwire_hash: hashlib names, plus crc32 (zlib), which is
# what many boot loaders and firmware tools print.
HASH_ALGORITHMS = ("sha256", "sha1", "sha512", "md5", "crc32")
READ_ENCODINGS = ("text", "base64", "hex")
_HASH_CHUNK = 1024 * 1024


def validate_range(offset: int, length: Optional[int]) -> None:
    """Refuse a negative ``offset`` or ``length``."""
    if offset < 0:
        raise SDWireArgumentError("invalid_argument", "offset must be 0 or more")
    if length is not None and length < 0:
        raise SDWireArgumentError("invalid_argument", "length must be 0 or more")


def validate_read_args(
    max_bytes: int, encoding: str, offset: int = 0, length: Optional[int] = None
) -> None:
    """Check the ``read_file`` arguments that don't depend on the file, so
    the front ends can refuse before switching the card."""
    if max_bytes <= 0:
        raise SDWireArgumentError(
            "invalid_argument", "max_bytes must be greater than 0"
        )
    if encoding not in READ_ENCODINGS:
        raise SDWireArgumentError(
            "invalid_argument",
            f"encoding must be one of: {', '.join(READ_ENCODINGS)}",
        )
    validate_range(offset, length)
    if length is not None and length > max_bytes:
        raise SDWireArgumentError(
            "size_limit_exceeded",
            f"length exceeds max_bytes ({length} > {max_bytes})",
        )


def _too_big(offset: int, nbytes: int, max_bytes: int) -> SDWireArgumentError:
    """The refusal for ``nbytes`` from ``offset`` to the end of a file being
    over ``max_bytes``."""
    what = "File" if offset == 0 else f"Rest of file from offset {offset}"
    return SDWireArgumentError(
        "size_limit_exceeded",
        f"{what} exceeds max_bytes ({nbytes} > {max_bytes})",
    )


def _new_hasher(algorithm: str):
    """A hashlib object for ``algorithm`` (None for crc32). Not used for
    security, which lets md5/sha1 work on a FIPS-mode host where the
    Python build allows it; where it doesn't, refused as unavailable."""
    import hashlib

    if algorithm == "crc32":
        return None
    try:
        return hashlib.new(algorithm, usedforsecurity=False)
    except ValueError as e:
        raise SDWireArgumentError(
            "algorithm_unavailable",
            f"{algorithm} is not available on this host ({e}); use sha256",
        ) from e


def validate_hash_args(
    algorithm: str, offset: int = 0, length: Optional[int] = None
) -> None:
    """Check the ``hash_file`` arguments that don't depend on the file,
    including that this host's Python can compute ``algorithm``."""
    if algorithm not in HASH_ALGORITHMS:
        raise SDWireArgumentError(
            "invalid_argument",
            f"algorithm must be one of: {', '.join(HASH_ALGORITHMS)}",
        )
    validate_range(offset, length)
    _new_hasher(algorithm)


def _range_span(size: int, offset: int, length: Optional[int]) -> int:
    """Bytes of a ``size``-byte file in [offset, offset+length), or to the
    end without ``length``. An offset at the end is an empty range; one
    past it is refused."""
    if offset > size:
        raise SDWireArgumentError(
            "offset_out_of_range",
            f"offset {offset} is past the end of the file ({size} bytes)",
        )
    remaining = size - offset
    return remaining if length is None else min(length, remaining)


class SDWireController:
    """Controls an SDWire SD card multiplexer."""

    def __init__(
        self, serial_number: str, device_type: str = "sdwirec", *, sbc=None, db=None
    ):
        """With ``sbc`` and ``db``, what it does to the card (switch,
        flash, file updates) is recorded in the activity stream against
        ``sbc``, and on the other boards assigned this SDWire with
        ``via=<sbc>`` (#57); every front end builds it so."""
        self.serial_number = serial_number
        self.device_type = device_type
        self._target = None
        if sbc is not None and db is not None:
            from labctl.core.audit import Target

            self._target = Target(db, sbc)

    def _run(self, action: str, fn, **kwargs):
        """``fn(touching)``, recorded as ``action`` when bound to a board.
        ``fn`` calls ``touching()`` just before it first switches the mux
        or writes the card: from then on the boards sharing this SDWire
        were affected too (:meth:`Target.run_shared`)."""
        if self._target is None:
            return fn(lambda: None)
        return self._target.run_shared(action, fn, self._sharers, **kwargs)

    def _sharers(self) -> list:
        """The boards assigned this SDWire (by serial number)."""
        from types import SimpleNamespace

        rows = self._target.db.execute(
            "SELECT s.id, s.name FROM sdwire_devices d"
            " JOIN sdwire_assignments a ON a.sdwire_device_id = d.id"
            " JOIN sbcs s ON s.id = a.sbc_id"
            " WHERE d.serial_number = ? ORDER BY s.name",
            (self.serial_number,),
        )
        return [SimpleNamespace(id=r["id"], name=r["name"]) for r in rows]

    def _get_device(self):
        """Find and return the sdwire device object by serial number."""
        try:
            from sdwire.backend.detect import (
                get_sdwire_devices,
                get_sdwirec_devices,
            )
        except ImportError as e:
            if not is_missing(e, "sdwire"):
                raise BrokenExtraError("sdwire", e) from e
            raise MissingExtraError("sdwire") from e

        all_devices = []
        try:
            all_devices.extend(get_sdwirec_devices())
        except Exception:
            pass
        try:
            all_devices.extend(get_sdwire_devices())
        except Exception:
            pass

        for dev in all_devices:
            if dev.serial_string == self.serial_number:
                return dev

        raise RuntimeError(
            f"SDWire device with serial '{self.serial_number}' not found. "
            "Is it connected?"
        )

    def ensure_present(self) -> None:
        """Raise RuntimeError unless the SDWire is connected."""
        self._get_device()

    def switch_to_dut(self) -> None:
        """Switch SD card to the DUT (target SBC boots from it)."""

        def run(touching: Callable[[], None]) -> None:
            logger.debug("Switching SDWire %s to DUT", self.serial_number)
            device = self._get_device()
            self._refuse_if_busy(getattr(device, "block_dev", None))
            self._refuse_if_mounted(getattr(device, "block_dev", None))
            touching()
            device.switch_dut()
            logger.debug("SDWire %s switched to DUT", self.serial_number)

        self._run("sdwire_to_dut", run)

    def switch_to_host(self) -> None:
        """Switch SD card to the host (dev machine can read/write it)."""

        def run(touching: Callable[[], None]) -> None:
            logger.debug("Switching SDWire %s to host", self.serial_number)
            device = self._get_device()
            self._refuse_if_busy(getattr(device, "block_dev", None))
            touching()
            device.switch_ts()
            logger.debug("SDWire %s switched to host", self.serial_number)

        self._run("sdwire_to_host", run)

    def _refuse_if_busy(
        self, block_dev: Optional[str], lasting_only: bool = False
    ) -> None:
        """Raise CardBusyError while a write labctl couldn't stop may still
        be running on this card (#71): switching or rewriting it then
        would corrupt it, or cut power to a card mid-write."""
        busy = card_writer.busy_reason(
            self.serial_number, block_dev, lasting_only=lasting_only
        )
        if busy is not None:
            raise busy

    def refuse_if_busy(self) -> None:
        """Refuse (CardWriteError, kind busy) if a write is still on this
        card, or labctl left one of its partitions mounted (#71). For
        callers to check before anything changes (the board's power off,
        the switch), so a refused card write changes nothing."""
        device = self._get_device()
        block_dev = getattr(device, "block_dev", None)
        self._refuse_if_busy(block_dev)
        # a partition labctl left mounted refuses the write later too
        self._refuse_if_mounted(block_dev)

    def _refuse_if_mounted(self, block_dev: Optional[str]) -> None:
        """Refuse (CardWriteError, kind busy) while labctl (any process)
        still has one of the card's partitions mounted, e.g. an unmount
        that timed out in another labctl process (#71). Before switching
        it to the board or overwriting it; concurrent reads may each have
        their own mount, so reads don't check this."""
        mounted = card_writer.mounted_refusal(block_dev)
        if mounted is not None:
            raise mounted

    def get_block_device(self, settle_time: float = 0) -> Optional[str]:
        """Get the block device path when SD card is connected to host.

        Validates the device has actual media (non-zero size) to avoid
        returning stale device nodes from previous enumerations.

        Args:
            settle_time: Seconds to wait for device to settle (0 = no wait)

        Returns /dev/sdX path or None if not available.
        """
        import time

        if settle_time > 0:
            time.sleep(settle_time)

        try:
            device = self._get_device()
            block_dev = getattr(device, "block_dev", None)

            if block_dev and _block_device_has_media(block_dev):
                return block_dev

            if block_dev:
                logger.debug("Block device %s has no media (stale node)", block_dev)

            return None

        except (MissingExtraError, BrokenExtraError):
            raise  # not "no card": say why sdwire can't be used
        except RuntimeError:
            return None

    def _block_node(self) -> Optional[str]:
        """The reader's block device node, whether or not it has media."""
        try:
            node = getattr(self._get_device(), "block_dev", None)
        except (MissingExtraError, BrokenExtraError):
            raise
        except RuntimeError:
            return None
        return node if node and os.path.exists(node) else None

    @staticmethod
    def _probe_media(block_dev: str) -> Optional[bool]:
        """Force the kernel to re-check the reader for media.

        ``/sys/block/<dev>/size`` lags a mux switch in both directions until
        the kernel next checks the reader (it polls removable disks only if
        ``block.events_dfl_poll_msecs`` is set, ~2 s on many distros, and
        otherwise only on open). Opening the device forces the check, so a
        one-sector read to /dev/null (``sudo dd`` is already permitted for
        flashing) answers: True = readable media, False = "No medium found",
        None = can't tell (no sudo rights, timeout, other errors). LC_ALL=C
        keeps dd's message in English so the match is locale-independent.
        """
        try:
            # Bounded like the writes (#71): a timeout SIGTERMs sudo (never
            # SIGKILL, which would orphan the root dd on a wedged reader);
            # one that can't be confirmed stopped marks the card busy.
            probe = card_writer.run_root_bounded(
                [
                    "sudo",
                    "-n",
                    "dd",
                    f"if={block_dev}",
                    "of=/dev/null",
                    "bs=512",
                    "count=1",
                    "status=none",
                ],
                timeout=10,
                what=f"media probe of {block_dev}",
                busy_keys=(block_dev,),
                env={**os.environ, "LC_ALL": "C"},
                hold_while_running=False,
            )
        except (OSError, RuntimeError) as e:
            logger.debug("Media probe of %s unavailable: %s", block_dev, e)
            return None
        if probe.returncode == 0:
            return True
        if "No medium found" in probe.stderr:
            return False
        logger.debug("Media probe of %s failed: %s", block_dev, probe.stderr.strip())
        return None

    def card_on_host(self) -> bool:
        """True if the SD card is currently switched to the host.

        Probes the reader (``_probe_media``) whenever its device node
        exists, even if the cached size says 0, so neither a just-switched-
        to-host card nor a just-switched-to-DUT card is misjudged. If the
        probe can't tell, fall back to the cached size.
        """
        node = self._block_node()
        if not node:
            return False
        if card_writer.busy_reason(self.serial_number, node) is not None:
            # A write labctl started (or a dd of=) is still on the card: it
            # is on the host. Don't add a root `dd if=` probe to its stuck
            # I/O; the caller's next step refuses the busy card (#71).
            return True
        probed = self._probe_media(node)
        if probed is not None:
            return probed
        return _block_device_has_media(node)

    def wait_for_host(
        self, timeout: float = 10.0, interval: float = 0.5
    ) -> Optional[str]:
        """After ``switch_to_host``, wait until the card is readable.

        Returns the block device, or None if it didn't appear in time
        (USB re-enumeration and media detection take a moment).
        """
        import time

        deadline = time.monotonic() + timeout
        while True:
            if self.card_on_host():
                return self.get_block_device() or self._block_node()
            if time.monotonic() >= deadline:
                return None
            time.sleep(interval)

    def flash_image(
        self,
        image_path: str,
        block_size: str = "4M",
        timeout: Optional[float] = None,
        format_name: Optional[str] = None,
        image_fd: Optional[int] = None,
        stall_timeout: float = card_writer.DEFAULT_STALL_SECONDS,
    ) -> dict:
        """Write an image to the SD card (see :meth:`_flash_image`),
        recorded as ``flash_image``."""
        return self._run(
            "flash_image",
            lambda touching: self._flash_image(
                image_path,
                block_size,
                timeout,
                format_name,
                image_fd,
                touching,
                stall_timeout=stall_timeout,
            ),
            summary=lambda r: {"bytes_written": r.get("bytes_written")},
            image=os.path.basename(format_name or image_path),
            file_id=_image_file_id(image_path, image_fd),
        )

    def _flash_image(
        self,
        image_path: str,
        block_size: str = "4M",
        timeout: Optional[float] = None,
        format_name: Optional[str] = None,
        image_fd: Optional[int] = None,
        touching=None,
        *,
        stall_timeout: float = card_writer.DEFAULT_STALL_SECONDS,
    ) -> dict:
        """Write an image to the SD card.

        Supports raw .img, .img.xz, and .img.gz files. Assumes the SD
        card is already switched to host mode.

        Args:
            image_path: Path to the image file (what is actually read)
            block_size: Block size for dd (default: 4M)
            timeout: Max seconds for the whole write (default: scales with
                the image, :func:`labctl.sdwire.writer.default_flash_timeout`)
            format_name: Name whose extension selects the format, if it
                differs from ``image_path``. Callers that resolved a symlink
                (e.g. ``latest.img.xz`` -> ``build-4711``) pass the name the
                user gave, so the format still follows it.
            image_fd: An already-open, checked descriptor for the image. When
                given, the data is read from it (fed to xz/gzip/dd on stdin)
                and ``image_path`` is only used for messages, so nothing
                re-opens the path after the caller's check, and root (dd)
                never opens a host path at all.
            touching: Called once the checks passed, just before the card
                is written (:meth:`_run`).
            stall_timeout: Stop when the card has taken no data for this
                many seconds (default 90).

        labctl reads the image (and runs xz/gzip) itself and feeds
        ``sudo dd`` through a pipe, so a timeout, a stall or any exception
        stops dd (end of input, and SIGTERM relayed by sudo) and the
        decompressor, and reaps them (:mod:`labctl.sdwire.writer`, #71).

        Returns:
            Dict with bytes_written and elapsed_seconds.

        Raises:
            RuntimeError: On validation failure.
            CardWriteError: The write failed, timed out, stalled or was
                interrupted; ``writer_stopped`` False means dd could not be
                confirmed stopped and the card may still be being written.
        """
        import time as time_mod

        block_dev = self.get_block_device()
        if not block_dev:
            raise RuntimeError(
                "Cannot determine block device. "
                "Is the SD card switched to host mode?"
            )

        # Safety checks
        self._refuse_if_busy(block_dev)
        self._refuse_if_mounted(block_dev)
        _validate_block_device(block_dev)
        _validate_image_file(image_path, format_name, image_fd=image_fd)
        fmt = format_name or image_path
        if fmt.endswith(".xz"):
            decompressor = ["xz", "-dc"]
        elif fmt.endswith(".gz"):
            decompressor = ["gzip", "-dc"]
        else:
            decompressor = None
        # Read from the checked descriptor when given, else open the path
        # here: labctl reads the image, so root (dd) never opens a host
        # path, and labctl controls dd's input (closing it stops dd).
        own_fd = None
        if image_fd is None:
            try:
                own_fd = image_fd_used = os.open(image_path, os.O_RDONLY | os.O_CLOEXEC)
            except OSError as e:
                # labctl reads the image itself (not root): say why it can't
                raise RuntimeError(
                    f"Cannot read image {image_path}: {e.strerror or e}"
                ) from e
        else:
            image_fd_used = image_fd
        try:
            st = os.fstat(image_fd_used)
            if not stat.S_ISREG(st.st_mode):
                # The write loop reads it directly and must never block on
                # it (a FIFO, a device swapped in after the check).
                raise RuntimeError(f"Not a regular file: {image_path}")
            os.lseek(image_fd_used, 0, os.SEEK_SET)
            image_size = st.st_size
            if timeout is None:
                timeout = card_writer.default_flash_timeout(
                    image_size, decompressor is not None
                )

            logger.info(
                "Flashing %s to %s via SDWire %s (bound %ss, stall %ss)",
                image_path,
                block_dev,
                self.serial_number,
                timeout,
                stall_timeout,
            )

            if touching is not None:
                touching()
            start = time_mod.monotonic()
            # No `sync` afterwards: dd writes with oflag=sync and ends with
            # conv=fsync, so the card has every block when dd exits.
            written = card_writer.write_image(
                block_dev=block_dev,
                block_size=block_size,
                source_fd=image_fd_used,
                decompressor=decompressor,
                timeout=timeout,
                stall_timeout=stall_timeout,
                busy_keys=(self.serial_number,),
            )
            elapsed = time_mod.monotonic() - start
        finally:
            if own_fd is not None:
                os.close(own_fd)

        return {
            # dd's own count: for .xz/.gz the expanded image, not the file
            "bytes_written": written,
            "elapsed_seconds": round(elapsed, 1),
            "block_device": block_dev,
        }

    def update_files(
        self,
        partition: int,
        file_pairs: list[tuple[str | int, str]],
        renames: list[tuple[str, str]] | None = None,
        deletes: list[str] | None = None,
        source_names: list[str] | None = None,
    ) -> dict[str, list[str]]:
        """Copy, rename and/or delete files on a partition (see
        :meth:`_update_files`), recorded as ``sdwire_update``."""
        return self._run(
            "sdwire_update",
            lambda touching: self._update_files(
                partition, file_pairs, renames, deletes, source_names, touching
            ),
            summary=lambda r: dict(r),
            partition=partition,
        )

    def _update_files(
        self,
        partition: int,
        file_pairs: list[tuple[str | int, str]],
        renames: list[tuple[str, str]] | None = None,
        deletes: list[str] | None = None,
        source_names: list[str] | None = None,
        touching=None,
    ) -> dict[str, list[str]]:
        """Copy, rename, and/or delete files on a partition on the SD card.

        Mounts the partition, performs operations in order (copies, renames,
        deletes), unmounts. Assumes SD card is already switched to host mode.

        Args:
            partition: Partition number (e.g., 1 for /dev/sdb1)
            file_pairs: List of (source, dest_path_relative_to_partition_root);
                source is a host path or an already-open, checked file
                descriptor (read from directly, never re-opened by path)
            renames: List of (old_name, new_name) relative to partition root
            deletes: List of filenames relative to partition root
            source_names: Optional file names for the copies, aligned with
                ``file_pairs``. When a destination is an existing
                directory the copy is named after this instead of the
                source path, so a caller that resolved a symlink (e.g.
                ``Image`` -> ``Image-6.1.55``) still gets ``Image``.
            touching: Called once the partition is mounted read-write,
                before anything is changed (:meth:`_run`).

        Returns:
            Dict with keys "copied", "renamed", "deleted", each a list of strings.

        Raises:
            RuntimeError: If block device not found, mount fails, or any op fails.
        """
        block_dev = self.get_block_device()
        if not block_dev:
            raise RuntimeError(
                "Cannot determine block device. "
                "Is the SD card switched to host mode?"
            )

        result = {"copied": [], "renamed": [], "deleted": []}
        copied_bytes = 0  # what umount/sync flush: their bound (#71)
        with self.host_mount(partition, mode="rw", owner_mount=True) as mount:
            if touching is not None:
                touching()
            # 1. Copies
            for i, (src, dest_relative) in enumerate(file_pairs):
                dest = mount.resolve_path(dest_relative)
                if source_names and os.path.isdir(dest):
                    dest = mount.resolve_path(
                        os.path.join(dest_relative, source_names[i])
                    )

                dest_dir = os.path.dirname(dest)
                if dest_dir and not os.path.exists(dest_dir):
                    os.makedirs(dest_dir, exist_ok=True)

                logger.info("Copying %s -> %s", src, dest_relative)
                if isinstance(src, int):
                    _copy_from_fd(src, dest)
                    written = dest
                else:
                    # dest may be a directory: copy2 returns the file it wrote
                    written = shutil.copy2(src, dest)
                try:
                    copied_bytes += os.path.getsize(written)
                except (OSError, TypeError):
                    pass  # gone already: nothing of it left to flush
                mount.copied_bytes = copied_bytes
                result["copied"].append(dest_relative)

            # 2. Renames
            for old_name, new_name in renames or []:
                old_path = mount.resolve_path(old_name)
                new_path = mount.resolve_path(new_name)

                if not os.path.exists(old_path):
                    raise RuntimeError(
                        f"Rename failed: '{old_name}' not found on partition"
                    )
                if os.path.exists(new_path):
                    raise RuntimeError(
                        f"Rename failed: '{new_name}' already exists on partition"
                    )

                new_dir = os.path.dirname(new_path)
                if new_dir and not os.path.exists(new_dir):
                    os.makedirs(new_dir, exist_ok=True)

                logger.info("Renaming %s -> %s", old_name, new_name)
                os.rename(old_path, new_path)
                result["renamed"].append(f"{old_name} -> {new_name}")

            # 3. Deletes
            for filename in deletes or []:
                file_path = mount.resolve_path(filename)

                if not os.path.exists(file_path):
                    raise RuntimeError(
                        f"Delete failed: '{filename}' not found on partition"
                    )
                if os.path.isdir(file_path):
                    raise RuntimeError(
                        f"Delete failed: '{filename}' is a directory, not a file"
                    )

                logger.info("Deleting %s", filename)
                os.remove(file_path)
                result["deleted"].append(filename)

        # umount has flushed the partition when it succeeded, but its
        # failure is ignored (host_mount), so sync is the flush that counts.
        # Bounded: on a wedged card it would block forever (#71).
        flushed = card_writer.run_root_bounded(
            ["sudo", "-n", "sync"],
            timeout=card_writer.flush_timeout(copied_bytes),
            what="sync after updating files",
            busy_keys=(self.serial_number, block_dev),
        )
        if flushed.returncode != 0:
            raise RuntimeError(f"sync failed: {(flushed.stderr or '').strip()}")
        return result

    @contextmanager
    def host_mount(self, partition: int, mode: str = "ro", owner_mount: bool = False):
        """Mount a partition on the SD card and yield a safe mount helper."""
        if mode not in {"ro", "rw"}:
            raise ValueError("mode must be 'ro' or 'rw'")

        block_dev = self.get_block_device()
        if not block_dev:
            raise RuntimeError(
                "Cannot determine block device. "
                "Is the SD card switched to host mode?"
            )
        # Never mount a card a writer may still be writing (#71): a card
        # left on the host after an unconfirmed stop is read in place.
        # Another read's unmount still within its bound doesn't count:
        # reads of one card may overlap.
        self._refuse_if_busy(block_dev, lasting_only=True)
        # Held while the partition is mounted, taken in one step with the
        # check: a write can't start under the mount, nor this mount under
        # a write that starts meanwhile (shared with other reads).
        mounted_hold = threading.Event()
        hold_keys = (self.serial_number, block_dev)
        card_writer.reserve_shared(hold_keys, f"a read of {block_dev}", mounted_hold)
        try:

            part_dev = f"{block_dev}{partition}"
            mount_point = tempfile.mkdtemp(prefix=card_writer.MOUNT_PREFIX)
            base = ["nosuid", "nodev", "noexec", "noatime"]
            if mode == "ro":
                attempts = [["ro", *extra, *base] for extra in _ro_no_replay(part_dev)]
            else:
                attempts = [[f"uid={os.getuid()},gid={os.getgid()}", *base]]

            logger.info("Mounting %s at %s (%s)", part_dev, mount_point, mode)

            last_err: Optional[subprocess.CalledProcessError] = None
            for options in attempts:
                try:
                    subprocess.run(
                        [
                            # -n, like umount/sync/dd: those run without a
                            # terminal (#71), so a mount made with a typed
                            # password could never be unmounted again.
                            "sudo",
                            "-n",
                            "mount",
                            "-o",
                            ",".join(options),
                            part_dev,
                            mount_point,
                        ],
                        check=True,
                        capture_output=True,
                        text=True,
                    )
                    last_err = None
                    break
                except subprocess.CalledProcessError as e:
                    last_err = e
            if last_err is not None:
                os.rmdir(mount_point)
                stderr = (last_err.stderr or "").strip()
                raise RuntimeError(
                    f"Failed to mount {part_dev}: {stderr}"
                ) from last_err

            mount = _MountedPartition(mount_point, owner_mount=owner_mount)
            body_error = None
            try:
                yield mount
            except BaseException as e:
                body_error = e
                raise
            finally:
                logger.info("Unmounting %s", mount_point)
                # Bounded (#71): umount flushes the partition first, which on a
                # wedged card can block forever; the bound grows with what an
                # rw caller copied (mount.copied_bytes). A timeout raises
                # CardWriteError, which says whether umount could be confirmed
                # stopped; so does a failed umount (the partition stays
                # mounted), so callers keep the card on the host.
                try:
                    unmounted = card_writer.run_root_bounded(
                        ["sudo", "-n", "umount", mount_point],
                        timeout=card_writer.flush_timeout(mount.copied_bytes),
                        what=f"umount of {part_dev}",
                        busy_keys=(self.serial_number, block_dev),
                    )
                    if unmounted.returncode != 0:
                        detail = (unmounted.stderr or "").strip() or (
                            f"exit status {unmounted.returncode}"
                        )
                        raise card_writer.CardWriteError(
                            f"umount of {part_dev} failed: {detail}; it is still "
                            f"mounted at {mount_point}",
                            kind=card_writer.FAILED,
                        )
                except card_writer.CardWriteError as e:
                    if body_error is None:
                        raise
                    # Don't hide why the body failed; keep the umount outcome
                    # (callers leave the card on the host for it).
                    if not isinstance(body_error, Exception):
                        body_error.card_write_error = e  # Ctrl-C: let it go on
                        raise body_error
                    raise e.with_message(f"{body_error}; then {e}") from body_error
                finally:
                    try:
                        os.rmdir(mount_point)
                    except OSError:
                        pass

        finally:
            card_writer.release(hold_keys, mounted_hold)

    def list_files(
        self,
        partition: int,
        path: str = "/",
        recursive: bool = False,
        max_entries: int = 1000,
    ) -> dict:
        """List entries on a partition with bounded output."""
        if max_entries <= 0:
            raise RuntimeError("max_entries must be greater than 0")

        with self.host_mount(partition, mode="ro") as mount:
            target = mount.resolve_path(path)
            if not os.path.exists(target):
                raise FileNotFoundError(path)
            if not os.path.isdir(target):
                raise NotADirectoryError(path)

            entries: list[dict] = []
            truncated = False
            pending = [(target, path.rstrip("/") or "/")]

            while pending:
                current_fs_path, current_display_path = pending.pop(0)
                try:
                    with os.scandir(current_fs_path) as it:
                        for entry in it:
                            if len(entries) >= max_entries:
                                truncated = True
                                break

                            entry_path = (
                                f"{current_display_path.rstrip('/')}/{entry.name}"
                                if current_display_path != "/"
                                else f"/{entry.name}"
                            )
                            entries.append(
                                _serialize_dir_entry(
                                    entry,
                                    path=entry_path,
                                    root=target,
                                )
                            )

                            if recursive and entry.is_dir(follow_symlinks=False):
                                pending.append((entry.path, entry_path))
                except PermissionError as e:
                    raise PermissionError(path) from e

                if truncated:
                    break

            return {
                "entries": entries,
                "truncated": truncated,
                "_truncated": truncated,
            }

    def _open_regular_file(self, mount, path: str):
        """Resolve ``path`` on a mounted partition to a regular file (no
        symlinks); return (host path, stat)."""
        target = mount.resolve_path(path)
        if not os.path.lexists(target):
            raise FileNotFoundError(path)
        if os.path.islink(target):
            raise SDWireSymlinkError(path, os.readlink(target))
        if not os.path.isfile(target):
            raise IsADirectoryError(path)
        return target, os.stat(target)

    def read_file(
        self,
        partition: int,
        path: str,
        max_bytes: int = 1024 * 1024,
        encoding: str = "text",
        offset: int = 0,
        length: Optional[int] = None,
    ) -> dict:
        """Read a file, or ``length`` bytes from ``offset`` (to the end
        without ``length``), from a partition with size and encoding guards.

        More than ``max_bytes`` to return is refused (SDWireArgumentError
        "size_limit_exceeded"), never cut short. ``bytes_read`` is how much
        was returned (less than ``length`` when the file ends first);
        ``truncated`` says the file goes on past it.
        """
        validate_read_args(max_bytes, encoding, offset, length)

        with self.host_mount(partition, mode="ro") as mount:
            target, stat_result = self._open_regular_file(mount, path)
            span = _range_span(stat_result.st_size, offset, length)
            if length is None and span > max_bytes:
                raise _too_big(offset, span, max_bytes)

            try:
                with open(target, "rb") as f:
                    f.seek(offset)
                    # Ask only for what the file holds: max_bytes and
                    # length can be far larger than the file (the CLI
                    # doesn't cap them) and read() allocates what it is
                    # asked for. With a length, one byte past the stat
                    # tells a file that grew since: then read on up to
                    # length, so a range of a growing file isn't cut at
                    # the old size (#79 review 6). Without one, the same
                    # byte leads to reading on up to one byte past
                    # max_bytes, to tell whether it still fits.
                    if length is not None:
                        data = f.read(min(span + 1, length))
                        if len(data) > span:
                            data += f.read(length - len(data))
                    else:
                        data = f.read(span + 1)
                        if len(data) > span:
                            data += f.read(max_bytes + 1 - len(data))
                    # The file can change between the stat and the read:
                    # "truncated" and the metadata describe the file as
                    # read, not as stat'ed.
                    more = f.read(1) != b""
                    stat_result = os.fstat(f.fileno())
            except PermissionError as e:
                raise PermissionError(path) from e

            if len(data) > max_bytes:
                # Grew since the stat. len(data) is only max_bytes + 1:
                # report the size from the fstat after the read, so the
                # message doesn't suggest raising max_bytes by one byte
                # (#79 review 7).
                grown = max(stat_result.st_size - offset, len(data))
                raise SDWireArgumentError(
                    "size_limit_exceeded",
                    f"{_too_big(offset, grown, max_bytes)} (it grew while "
                    "being read)",
                )

            metadata = _serialize_stat(stat_result, owner_mount=False)

            if encoding == "text":
                try:
                    content = data.decode("utf-8")
                except UnicodeDecodeError as e:
                    raise ValueError("binary_content") from e
            elif encoding == "base64":
                import base64

                content = base64.b64encode(data).decode("ascii")
            else:
                content = data.hex()

            return {
                "content": content,
                "encoding": encoding,
                **metadata,
                "offset": offset,
                "bytes_read": len(data),
                "truncated": more,
            }

    def hash_file(
        self,
        partition: int,
        path: str,
        algorithm: str = "sha256",
        offset: int = 0,
        length: Optional[int] = None,
    ) -> dict:
        """Hash a file, or ``length`` bytes from ``offset`` (to the end
        without ``length``), on a partition. Reads in chunks, so a file of
        any size is hashed without holding it in memory.

        ``digest`` is lowercase hex (crc32: 8 digits). ``bytes_hashed`` is
        how much was hashed, less than ``length`` when the file ends first.
        The metadata is the file's after hashing; ``changed`` is true when
        its size or mtime moved while it was hashed.
        """
        import zlib

        validate_hash_args(algorithm, offset, length)

        with self.host_mount(partition, mode="ro") as mount:
            target, stat_result = self._open_regular_file(mount, path)
            span = _range_span(stat_result.st_size, offset, length)

            crc = 0
            hasher = _new_hasher(algorithm)
            hashed = 0
            try:
                with open(target, "rb") as f:
                    f.seek(offset)
                    while hashed < span:
                        chunk = f.read(min(_HASH_CHUNK, span - hashed))
                        if not chunk:
                            break  # the file shrank since the stat
                        if hasher is None:
                            crc = zlib.crc32(chunk, crc)
                        else:
                            hasher.update(chunk)
                        hashed += len(chunk)
                    # As read_file does: describe the file as hashed, and
                    # say when it moved under the hash (#79 review 5).
                    after = os.fstat(f.fileno())
            except PermissionError as e:
                raise PermissionError(path) from e

            changed = (after.st_size, after.st_mtime_ns) != (
                stat_result.st_size,
                stat_result.st_mtime_ns,
            )
            return {
                "algorithm": algorithm,
                "digest": f"{crc:08x}" if hasher is None else hasher.hexdigest(),
                **_serialize_stat(after, owner_mount=False),
                "offset": offset,
                "bytes_hashed": hashed,
                "changed": changed,
            }

    def get_disk_info(self) -> dict:
        """Return partition and filesystem metadata for the current SD card."""
        block_dev = self.get_block_device()
        if not block_dev:
            raise RuntimeError(
                "Cannot determine block device. "
                "Is the SD card switched to host mode?"
            )
        self._refuse_if_busy(block_dev, lasting_only=True)  # a read, as host_mount

        try:
            parted = subprocess.run(
                [
                    "sudo",
                    "parted",
                    "-s",
                    "-m",
                    block_dev,
                    "unit",
                    "MiB",
                    "print",
                    "free",
                ],
                check=True,
                capture_output=True,
                text=True,
            )
        except OSError as e:
            raise RuntimeError(f"Failed to read partition table: {e}") from e
        except subprocess.CalledProcessError as e:
            stderr = (e.stderr or "").strip()
            raise RuntimeError(f"Failed to read partition table: {stderr}") from e

        return _parse_parted_output(block_dev, parted.stdout)


class _MountedPartition:
    def __init__(self, mount_point: str, owner_mount: bool = False):
        self.mount_point = mount_point
        self.owner_mount = owner_mount
        # Bytes written through this mount: its umount/sync bound (#71).
        self.copied_bytes = 0
        self._real_mount = os.path.realpath(mount_point)

    def resolve_path(self, path: str) -> str:
        relative = path.lstrip("/")
        full = os.path.normpath(os.path.join(self.mount_point, relative))
        if os.path.commonpath([self.mount_point, full]) != self.mount_point:
            raise RuntimeError(f"Path traversal rejected: '{path}' escapes partition")

        parent = full if full == self.mount_point else os.path.dirname(full)
        real_parent = os.path.realpath(parent)
        if (
            not real_parent.startswith(self._real_mount + "/")
            and real_parent != self._real_mount
        ):
            raise RuntimeError(
                f"Path traversal rejected: '{path}' escapes partition via symlink"
            )
        if os.path.lexists(full):
            real_full = os.path.realpath(full)
            if (
                not real_full.startswith(self._real_mount + "/")
                and real_full != self._real_mount
            ):
                raise RuntimeError(
                    f"Path traversal rejected: '{path}' target escapes partition"
                )
        return full


def _serialize_mtime(timestamp: float) -> str:
    # timezone.utc rather than datetime.UTC: the latter is Python 3.11+.
    utc = datetime.fromtimestamp(timestamp, timezone.utc)
    return utc.isoformat().replace("+00:00", "Z")


def _serialize_stat(stat_result, owner_mount: bool) -> dict:
    mode = stat_result.st_mode & 0o7777
    if owner_mount:
        mode &= ~0o200
    return {
        "size": stat_result.st_size,
        "mtime": _serialize_mtime(stat_result.st_mtime),
        "mode": f"{mode:04o}",
    }


def _serialize_dir_entry(entry, path: str, root: str) -> dict:
    stat_result = entry.stat(follow_symlinks=False)
    if entry.is_file(follow_symlinks=False):
        entry_type = "file"
    elif entry.is_dir(follow_symlinks=False):
        entry_type = "dir"
    elif entry.is_symlink():
        entry_type = "symlink"
    else:
        entry_type = "other"

    rel_path = os.path.relpath(entry.path, root)
    return {
        "path": path,
        "name": entry.name,
        "relative_path": "." if rel_path == "." else rel_path,
        "type": entry_type,
        **_serialize_stat(stat_result, owner_mount=False),
    }


def _parse_parted_output(block_dev: str, output: str) -> dict:
    try:
        blkid = subprocess.run(
            ["sudo", "blkid", "-o", "export", block_dev],
            check=False,
            capture_output=True,
            text=True,
        )
        base_device_meta = _parse_blkid_export(blkid.stdout)
    except Exception:
        base_device_meta = {}

    partitions = []
    free_regions = []
    device_total_bytes = None
    disklabel_type = None

    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("BYT;"):
            continue
        parts = [segment.strip('"') for segment in line.split(":")]
        if line.startswith(block_dev + ":"):
            if len(parts) >= 6:
                device_total_bytes = _mib_to_bytes(parts[1])
                disklabel_type = parts[5] or None
            continue
        if parts[0] in {"Number", "Model", "Disk", "Sector", "Partition", ""}:
            continue
        if len(parts) < 5:
            continue

        start_mib = _parse_mib(parts[1])
        end_mib = _parse_mib(parts[2])
        size_mib = _parse_mib(parts[3])
        if parts[4].rstrip(";") == "free":
            free_regions.append(
                {
                    "start_mib": start_mib,
                    "end_mib": end_mib,
                    "size_mib": size_mib,
                }
            )
            continue

        part_num = int(parts[0])
        part_dev = f"{block_dev}{part_num}"
        try:
            blkid_part = subprocess.run(
                ["sudo", "blkid", "-o", "export", part_dev],
                check=False,
                capture_output=True,
                text=True,
            )
            part_meta = _parse_blkid_export(blkid_part.stdout)
        except Exception:
            part_meta = {}

        partitions.append(
            {
                "num": part_num,
                "start_mib": start_mib,
                "end_mib": end_mib,
                "size_mib": size_mib,
                "type": parts[4] or None,
                "label": parts[5] or part_meta.get("LABEL"),
                "flags": (
                    [flag for flag in parts[6].rstrip(";").split(",") if flag]
                    if len(parts) > 6 and parts[6].rstrip(";")
                    else []
                ),
                "partuuid": part_meta.get("PARTUUID"),
                "filesystem_uuid": part_meta.get("UUID"),
                "mount_status": "mounted" if _is_mounted(part_dev) else "clean",
            }
        )

    if device_total_bytes is None:
        raise RuntimeError("Unable to parse partition table")

    return {
        "device_total_bytes": device_total_bytes,
        "disklabel_type": disklabel_type or base_device_meta.get("PTTYPE"),
        "partitions": partitions,
        "free_space_regions": free_regions,
    }


def _parse_blkid_export(output: str) -> dict[str, str]:
    result = {}
    for line in output.splitlines():
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        result[key.strip()] = value.strip()
    return result


def _parse_mib(value: str) -> float:
    return float(value.removesuffix("MiB"))


def _mib_to_bytes(value: str) -> int:
    return int(round(_parse_mib(value) * 1024 * 1024))


def _is_mounted(device: str) -> bool:
    try:
        with open("/proc/mounts") as f:
            for line in f:
                mount_dev = line.split()[0] if line.strip() else ""
                if mount_dev == device:
                    return True
    except OSError:
        return False
    return False


def _validate_block_device(block_dev: str) -> None:
    """Validate a block device is safe to write to.

    Checks:
    - Device has media (non-zero size)
    - Device is not too large (max 256 GB — not a system disk)
    - No partitions are currently mounted

    Raises:
        RuntimeError: If any check fails.
    """
    dev_name = os.path.basename(block_dev)
    size_path = f"/sys/block/{dev_name}/size"

    try:
        with open(size_path) as f:
            sectors = int(f.read().strip())
    except (OSError, ValueError):
        raise RuntimeError(f"Cannot read size of {block_dev}")

    if sectors == 0:
        raise RuntimeError(f"Block device {block_dev} reports 0 size (no media?)")

    # 512 bytes per sector; 256 GB max
    size_bytes = sectors * 512
    max_bytes = 256 * 1024 * 1024 * 1024
    if size_bytes > max_bytes:
        size_gb = size_bytes / (1024**3)
        raise RuntimeError(
            f"Block device {block_dev} is {size_gb:.0f} GB — too large for SD card "
            f"(max 256 GB). Refusing to write for safety."
        )

    # Check no partitions are mounted
    try:
        with open("/proc/mounts") as f:
            mounts = f.read()
        if block_dev in mounts or f"{block_dev}p" in mounts:
            raise RuntimeError(
                f"Block device {block_dev} has mounted partitions. "
                f"Unmount before flashing."
            )
        # Also check numbered partitions (e.g., /dev/sdb1)
        for line in mounts.splitlines():
            mount_dev = line.split()[0] if line.strip() else ""
            if mount_dev.startswith(block_dev):
                raise RuntimeError(
                    f"Partition {mount_dev} is mounted. Unmount before flashing."
                )
    except OSError:
        pass  # /proc/mounts not available — skip check


def _copy_from_fd(src_fd: int, dest: str) -> None:
    """Copy an open file to ``dest`` like ``shutil.copy2``, by descriptor.

    Reads from the start of ``src_fd`` (the caller's checked handle), then
    copies mode and timestamps best-effort (FAT filesystems may refuse).
    """
    os.lseek(src_fd, 0, os.SEEK_SET)
    with open(dest, "wb") as out:
        while chunk := os.read(src_fd, 1024 * 1024):
            out.write(chunk)
    st = os.fstat(src_fd)
    try:
        os.chmod(dest, stat.S_IMODE(st.st_mode))
        os.utime(dest, ns=(st.st_atime_ns, st.st_mtime_ns))
    except OSError as e:
        logger.debug("Could not copy metadata to %s: %s", dest, e)


def _validate_image_file(
    image_path: str,
    format_name: Optional[str] = None,
    image_fd: Optional[int] = None,
) -> None:
    """Validate an image file before flashing.

    With ``image_fd`` the open file itself is checked (no path lookup).

    Raises:
        RuntimeError: If the file is invalid.
    """
    if image_fd is not None:
        if not stat.S_ISREG(os.fstat(image_fd).st_mode):
            raise RuntimeError(f"Not a regular file: {image_path}")
    elif not os.path.exists(image_path):
        raise RuntimeError(f"Image file not found: {image_path}")
    elif not os.path.isfile(image_path):
        raise RuntimeError(f"Not a regular file: {image_path}")

    supported = (".img", ".img.xz", ".img.gz")
    name = format_name or image_path
    if not any(name.endswith(ext) for ext in supported):
        raise RuntimeError(
            f"Unsupported image format: {name}. " f"Supported: {', '.join(supported)}"
        )


# On-disk signatures of the filesystems whose read-only mount would replay
# a journal/log: (offset, magic). Used when udev hasn't probed the partition.
_REPLAYING_FS_MAGIC = {
    "ext4": (1080, b"\x53\xef"),  # s_magic 0xEF53 (ext2/3/4)
    "xfs": (0, b"XFSB"),
    "f2fs": (1024, b"\x10\x20\xf5\xf2"),  # 0xF2F52010 little-endian
    "btrfs": (65600, b"_BHRfS_M"),
}
_FS_PROBE_BYTES = 17 * 4096  # covers the btrfs superblock at 64 KiB


def _parent_disk(part_dev: str) -> str:
    """/dev/sda1 -> /dev/sda, /dev/mmcblk0p1 -> /dev/mmcblk0."""
    m = re.match(r"^(/dev/(?:mmcblk|nvme|loop)\S*?\d+)p\d+$", part_dev)
    if m:
        return m.group(1)
    return re.sub(r"\d+$", "", part_dev)


def _fs_by_magic(part_dev: str) -> Optional[str]:
    """Identify a journal-replaying filesystem from its on-disk signature.

    Returns a key of ``_REPLAYING_FS_MAGIC``, ``"other"`` if none matches
    (no journal replay to worry about), or None if the partition can't be
    read. Reads the first 68 KiB with ``sudo dd`` (already permitted).
    """
    try:
        # Bounded without SIGKILL to sudo (#71), as _probe_media.
        head = card_writer.run_root_bounded(
            [
                "sudo",
                "-n",
                "dd",
                f"if={part_dev}",
                "bs=4096",
                f"count={_FS_PROBE_BYTES // 4096}",
                "status=none",
            ],
            timeout=10,
            what=f"filesystem probe of {part_dev}",
            # the whole disk: the key busy checks look up (not sda1)
            busy_keys=(_parent_disk(part_dev),),
            text=False,
            hold_while_running=False,
        )
    except (OSError, RuntimeError):
        return None
    if head.returncode != 0 or not head.stdout:
        return None
    data = head.stdout
    for fstype, (offset, magic) in _REPLAYING_FS_MAGIC.items():
        if data[offset : offset + len(magic)] == magic:
            return fstype
    return "other"


def _ro_no_replay(part_dev: str) -> list[list[str]]:
    """Extra mount options, in order to try, so a read-only mount never writes.

    A plain ``-o ro`` mount of ext3/ext4 (and XFS, F2FS, btrfs) still
    replays a dirty journal/log, which writes to the card; a dirty journal
    is normal after a board loses power. ``noload`` / ``norecovery`` /
    ``nologreplay`` skip the replay (the view may then miss the last
    unflushed changes, which is fine for reading).

    The type comes from ``lsblk`` (udev's probe, no root). udev probes
    asynchronously, so right after a mux switch it may not know yet; then
    the on-disk signature decides (``_fs_by_magic``). Plain ``ro`` is used
    only for a filesystem positively identified as non-replaying. If the
    type can't be determined at all, only ``noload`` is tried: a clear mount
    failure beats a silent write.
    """
    try:
        fstype = subprocess.run(
            ["lsblk", "-no", "FSTYPE", part_dev],
            capture_output=True,
            text=True,
            timeout=10,
        ).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        fstype = ""
    if not fstype:
        fstype = _fs_by_magic(part_dev) or ""
    if fstype in {"ext2", "ext3", "ext4"}:
        return [["noload"]]
    if fstype in {"xfs", "f2fs"}:
        return [["norecovery"]]
    if fstype == "btrfs":
        # Both skip log replay: rescue=nologreplay on kernels >= 5.9,
        # nologreplay before that.
        return [["rescue=nologreplay"], ["nologreplay"]]
    if fstype:
        return [[]]  # identified, non-replaying (e.g. vfat, exfat, "other")
    return [["noload"]]


def _block_device_has_media(block_dev: str) -> bool:
    """Check if a block device has actual media (non-zero size)."""
    if not block_dev or not os.path.exists(block_dev):
        return False
    size_path = f"/sys/block/{os.path.basename(block_dev)}/size"
    try:
        with open(size_path) as f:
            return int(f.read().strip()) > 0
    except (OSError, ValueError):
        return False


def discover_sdwire_devices(errors: Optional[list[str]] = None) -> list[dict]:
    """Discover all connected SDWire devices.

    Returns a list of dicts with serial_number, device_type, and block_dev.
    Detects both SDWireC (Realtek) and legacy SDWire (FTDI) devices.

    A scan that fails, or a device whose serial can't be read, is skipped;
    the error is added to ``errors`` when given, so a caller can tell "not
    connected" from "couldn't look".
    """
    try:
        from sdwire.backend.detect import (
            get_sdwire_devices,
            get_sdwirec_devices,
        )
    except ImportError as e:
        if not is_missing(e, "sdwire"):
            raise BrokenExtraError("sdwire", e) from e
        raise MissingExtraError("sdwire") from e

    results = []
    seen_serials = set()

    # Legacy SDWire (FTDI-based, VID 04E8:6001)
    try:
        for dev in get_sdwirec_devices():
            serial = dev.serial_string
            if serial and serial not in seen_serials:
                seen_serials.add(serial)
                results.append(
                    {
                        "serial_number": serial,
                        "device_type": "sdwire",
                        "product": getattr(dev, "product_string", ""),
                        "manufacturer": getattr(dev, "manufacturer_string", ""),
                        "block_dev": getattr(dev, "block_dev", None),
                    }
                )
    except Exception as e:
        if errors is not None:
            errors.append(str(e) or type(e).__name__)

    # SDWireC (Realtek-based, VID 0BDA:0316)
    # get_sdwire_devices() also returns legacy devices, so deduplicate
    try:
        for dev in get_sdwire_devices():
            serial = dev.serial_string
            if not serial and errors is not None:
                errors.append("a connected device's serial number can't be read")
            if serial and serial not in seen_serials:
                seen_serials.add(serial)
                results.append(
                    {
                        "serial_number": serial,
                        "device_type": "sdwirec",
                        "product": getattr(dev, "product_string", ""),
                        "manufacturer": getattr(dev, "manufacturer_string", ""),
                        "block_dev": getattr(dev, "block_dev", None),
                    }
                )
    except Exception as e:
        if errors is not None:
            errors.append(str(e) or type(e).__name__)

    # The library reports a failed USB enumeration (e.g. no libusb) as no
    # devices: ask pyusb itself.
    if errors is not None and not errors:
        try:
            import usb.core

            list(usb.core.find(find_all=True) or [])
        except Exception as e:
            errors.append(str(e) or type(e).__name__)

    return results


class SDWireSerialError(ValueError):
    """A serial number to register that no connected SDWire device has, or
    that couldn't be checked."""


def require_connected_serial(
    name: str, serial_number: str, corrected: str, force: str
) -> dict:
    """Check a device to register against the connected ones (#82).

    Args:
        name: Name it is to be registered under
        serial_number: Serial number it is to be registered with
        corrected: The front end's call with the two the other way round,
            shown when they look swapped
        force: How the front end's caller skips this check

    Returns:
        The connected device's entry from ``discover_sdwire_devices``

    Raises:
        SDWireSerialError: No connected device has the serial number, or
            discovery isn't available to tell
    """
    errors: list[str] = []
    try:
        devices = discover_sdwire_devices(errors)
    except Exception as e:
        devices = []
        errors.append(str(e) or type(e).__name__)

    found = {d["serial_number"]: d for d in devices}
    if serial_number in found:
        return found[serial_number]
    listing = (
        f"Connected: {', '.join(found)}." if found else "No SDWire devices were found."
    )
    if name in found:
        failed = f" (part of discovery failed: {'; '.join(errors)})" if errors else ""
        raise SDWireSerialError(
            f"The name and serial number look swapped: '{name}' is the serial "
            f"number of a connected SDWire device and '{serial_number}' was "
            f"not found{failed}. {listing} Did you mean: {corrected}"
        )
    if errors:
        raise SDWireSerialError(
            f"Can't check serial number '{serial_number}': SDWire discovery "
            f"failed ({'; '.join(errors)}). {listing} Use {force} to register "
            "it unchecked."
        )
    raise SDWireSerialError(
        f"No connected SDWire device has serial number '{serial_number}'. "
        f"{listing} Use {force} to register a device that isn't plugged in."
    )
