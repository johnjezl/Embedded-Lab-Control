"""Card writes can always be stopped (#71): labctl.sdwire.writer.

Every process here is a fake on PATH in tmp_path (``sudo``, ``dd``,
``xz``, ``gzip``, ``sync``), never the real one: the fixture checks that
``sudo`` resolves to the fake before each test, and the "card" is a file.
The fake sudo behaves like sudo in fork mode: it runs the command as its
child, relays SIGTERM/SIGINT/SIGHUP/SIGQUIT to it, and exits only after
the command has (sudo(8), "Process model", "Signal handling").
"""

import gzip
import json
import lzma
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from labctl.sdwire import writer

pytestmark = pytest.mark.allow_sudo  # only the fake: see the fakes fixture

FAKE_SUDO = r"""
import os, signal, subprocess, sys
here = os.path.dirname(os.path.abspath(__file__))
pids = os.environ["FAKE_PIDS"]
open(os.path.join(pids, "sudo.%d" % os.getpid()), "w").close()
import json
args = sys.argv[1:]
if args[:1] != ["-n"]:
    sys.exit("fake sudo: expected -n")
_cfg = json.load(open(os.path.join(here, "fake.json"))).get("sudo", {})
if _cfg.get("refuse"):
    sys.stderr.write("sudo: a password is required\n")
    sys.exit(1)
if _cfg.get("warn"):
    sys.stderr.write("sudo: unable to resolve host lab: Name or service not known\n")
    sys.stderr.flush()
args = args[1:]
child = None
pending = []
def relay(sig, frame):
    if child is None:
        pending.append(sig)
    else:
        try:
            child.send_signal(sig)
        except ProcessLookupError:
            pass
for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP, signal.SIGQUIT):
    signal.signal(s, relay)
# Only the fakes next to this file: never a real command.
child = subprocess.Popen([os.path.join(here, args[0])] + args[1:])
for s in pending:
    child.send_signal(s)
rc = child.wait()
if rc < 0:
    signal.signal(-rc, signal.SIG_DFL)
    os.kill(os.getpid(), -rc)
sys.exit(rc)
"""

FAKE_DD = r"""
import json, os, signal, sys, time
here = os.path.dirname(os.path.abspath(__file__))
cfg = json.load(open(os.path.join(here, "fake.json"))).get("dd", {})
with open(os.path.join(os.environ["FAKE_PIDS"], "dd.%d" % os.getpid()), "w") as f:
    json.dump(sys.argv[1:], f)
args = dict(a.split("=", 1) for a in sys.argv[1:] if "=" in a)
units = {"K": 1024, "M": 1024 * 1024}
bs = args["bs"]
bs = int(bs[:-1]) * units[bs[-1]] if bs[-1] in units else int(bs)
term_at = []
ignore = cfg.get("ignore_term")  # None: die at once; seconds; "forever"
if ignore is not None:
    signal.signal(signal.SIGTERM, lambda s, f: term_at.append(time.monotonic()))
def check_term():
    if term_at and ignore != "forever" and time.monotonic() - term_at[0] >= ignore:
        os._exit(143)
def idle():
    while True:  # stuck in a "write": takes nothing more, never exits
        check_term()
        time.sleep(0.02)
total = 0
start = time.monotonic()
out = open(args["of"], "wb")
if cfg.get("hang"):
    idle()
while True:
    check_term()
    if "stall_after" in cfg and total >= cfg["stall_after"]:
        idle()
    block = sys.stdin.buffer.read(bs)
    if not block:
        break
    if cfg.get("delay"):
        time.sleep(cfg["delay"])
    out.write(block)
    out.flush()
    total += len(block)
    if "exit_after" in cfg and total >= cfg["exit_after"]:
        sys.exit(0)  # ends early without an error
    if "fail_after" in cfg and total >= cfg["fail_after"]:
        sys.stderr.write("dd: error writing '%s': Input/output error\n" % args["of"])
        sys.exit(1)
    sys.stderr.write("%d bytes (%d B) copied, %.1f s, 1 MB/s\r"
                     % (total, total, time.monotonic() - start))
    sys.stderr.flush()
out.close()
sys.stderr.write("\n%d+0 records in\n%d+0 records out\n%d bytes copied\n"
                 % (total // bs, total // bs, total))
"""

FAKE_DECOMPRESSOR = r"""
import gzip, json, lzma, os, sys, time
here = os.path.dirname(os.path.abspath(__file__))
name = os.path.basename(__file__)
cfg = json.load(open(os.path.join(here, "fake.json"))).get(name, {})
open(os.path.join(os.environ["FAKE_PIDS"], "%s.%d" % (name, os.getpid())), "w").close()
if sys.argv[1:] != ["-dc"]:
    sys.exit("fake %s: expected -dc and stdin" % name)
if cfg.get("hang"):
    while True:
        time.sleep(1)
data = (lzma if name == "xz" else gzip).decompress(sys.stdin.buffer.read())
if cfg.get("fail"):
    sys.stdout.buffer.write(data[: len(data) // 2])
    sys.stderr.write("%s: (stdin): Compressed data is corrupt\n" % name)
    sys.exit(1)
sys.stdout.buffer.write(data)
"""

FAKE_SYNC = r"""
import json, os, signal, time
here = os.path.dirname(os.path.abspath(__file__))
name = os.path.basename(__file__)
cfg = json.load(open(os.path.join(here, "fake.json"))).get(name, {})
open(os.path.join(os.environ["FAKE_PIDS"], "%s.%d" % (name, os.getpid())), "w").close()
if cfg.get("ignore_term"):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
while cfg.get("hang"):
    time.sleep(0.05)
time.sleep(cfg.get("delay", 0))
"""


class Fakes:
    def __init__(self, root: Path):
        self.root = root
        self.bin = root / "bin"
        self.pids = root / "pids"
        self.card = root / "card"  # stands in for /dev/sdX
        self.bin.mkdir()
        self.pids.mkdir()
        for name, body in (
            ("sudo", FAKE_SUDO),
            ("dd", FAKE_DD),
            ("xz", FAKE_DECOMPRESSOR),
            ("gzip", FAKE_DECOMPRESSOR),
            ("sync", FAKE_SYNC),
            ("umount", FAKE_SYNC),
        ):
            path = self.bin / name
            path.write_text(f"#!{sys.executable}\n{body}")
            path.chmod(0o755)
        self.configure()

    def configure(self, **cfg) -> None:
        (self.bin / "fake.json").write_text(json.dumps(cfg))

    def started(self, name: str) -> list[int]:
        return [int(p.name.split(".")[1]) for p in self.pids.glob(f"{name}.*")]

    def running(self) -> list[tuple[str, int]]:
        """The fakes still running (not exited or zombie), by pid; a pid
        reused by another process doesn't count (its cmdline differs)."""
        alive = []
        for p in self.pids.iterdir():
            name, pid = p.name.split(".")
            try:
                stat = Path(f"/proc/{pid}/stat").read_text()
                cmdline = Path(f"/proc/{pid}/cmdline").read_bytes()
            except OSError:
                continue
            if stat.rsplit(")", 1)[1].split()[0] == "Z":
                continue
            if str(self.bin).encode() in cmdline:
                alive.append((name, int(pid)))
        return alive

    def kill_all(self) -> None:
        for _, pid in self.running():
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


@pytest.fixture
def fakes(tmp_path, monkeypatch):
    f = Fakes(tmp_path)
    monkeypatch.setenv("PATH", f"{f.bin}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_PIDS", str(f.pids))
    for tool in ("sudo", "dd", "xz", "gzip", "sync", "umount"):
        assert shutil.which(tool) == str(f.bin / tool), tool
    # Every Popen of sudo in this test must resolve to the fake.
    real_init = subprocess.Popen.__init__

    def checked(self, args, *a, **kw):
        if isinstance(args, (list, tuple)) and args and args[0] == "sudo":
            assert shutil.which("sudo") == str(f.bin / "sudo")
        return real_init(self, args, *a, **kw)

    monkeypatch.setattr(subprocess.Popen, "__init__", checked)
    monkeypatch.setattr(writer, "KILL_GRACE_SECONDS", 2.0)
    monkeypatch.setattr(writer, "RESIGNAL_SECONDS", 0.3)
    yield f
    # A process that is exiting (its child just died) gets a moment; one
    # still running after that was left behind.
    end = time.monotonic() + 5
    while f.running() and time.monotonic() < end:
        time.sleep(0.05)
    leftover = f.running()
    f.kill_all()
    assert not leftover, f"processes left running: {leftover}"


IMAGE = bytes(range(256)) * 256  # 64 KiB
FORMATS = ["img", "xz", "gz"]
DECOMPRESSOR = {"img": None, "xz": ["xz", "-dc"], "gz": ["gzip", "-dc"]}


def _image(tmp_path, fmt, data=IMAGE) -> int:
    path = tmp_path / f"image.{fmt}"
    packed = {"img": data, "xz": lzma.compress(data), "gz": gzip.compress(data)}
    path.write_bytes(packed[fmt])
    return os.open(path, os.O_RDONLY)


def _write(fakes, fmt, *, timeout=30, stall=1.0, bs="4K", keys=("sdw-1",), **kw):
    fd = _image(fakes.root, fmt, **kw)
    try:
        return writer.write_image(
            block_dev=str(fakes.card),
            block_size=bs,
            source_fd=fd,
            decompressor=DECOMPRESSOR[fmt],
            timeout=timeout,
            stall_timeout=stall,
            busy_keys=keys,
        )
    finally:
        os.close(fd)


def _fail(fakes, fmt, **kw) -> tuple[writer.CardWriteError, float]:
    start = time.monotonic()
    with pytest.raises(writer.CardWriteError) as info:
        _write(fakes, fmt, **kw)
    return info.value, time.monotonic() - start


@pytest.mark.parametrize("fmt", FORMATS)
def test_writes_the_whole_image(fakes, fmt):
    assert _write(fakes, fmt) == len(IMAGE)
    assert fakes.card.read_bytes() == IMAGE
    assert fakes.started("sudo") and fakes.started("dd")


def test_dd_never_opens_the_image(fakes):
    """dd reads labctl's pipe (no if=: root never opens a host path),
    writes the card synchronously, and reports progress."""
    _write(fakes, "img")
    (pid,) = fakes.started("dd")
    argv = json.loads((fakes.pids / f"dd.{pid}").read_text())
    assert not any(a.startswith("if=") for a in argv)
    assert {"oflag=sync", "conv=fsync", "status=progress", "iflag=fullblock"} <= set(
        argv
    )
    assert f"of={fakes.card}" in argv


@pytest.mark.parametrize("fmt", FORMATS)
def test_stall_after_progress_is_stopped(fakes, fmt):
    """The incident: some progress, then nothing. Stopped within the stall
    window plus the grace period, and reaped."""
    fakes.configure(dd={"stall_after": 8192})
    err, took = _fail(fakes, fmt, stall=1.0)
    assert err.kind == writer.STALLED and err.writer_stopped
    assert "stalled (no progress for 1s), and was stopped" in str(err)
    assert "dd has exited after 8192 bytes" in str(err)
    assert took < 1.0 + writer.KILL_GRACE_SECONDS
    assert writer.busy_reason("sdw-1", str(fakes.card)) is None


@pytest.mark.parametrize("fmt", FORMATS)
def test_writer_ignoring_sigterm_for_a_while_is_reaped(fakes, fmt):
    """dd stuck in a write that returns after a while: the first SIGTERM
    has no effect until then, and labctl waits for it."""
    fakes.configure(dd={"stall_after": 4096, "ignore_term": 0.8})
    err, took = _fail(fakes, fmt, stall=0.5)
    assert err.kind == writer.STALLED and err.writer_stopped
    assert 0.5 + 0.8 <= took < 0.5 + writer.KILL_GRACE_SECONDS
    assert not writer.dd_writers_on(str(fakes.card))


@pytest.mark.parametrize("fmt", FORMATS)
def test_writer_that_hangs_forever_is_reported_and_reaped_later(fakes, fmt):
    """dd never returns from its write (ignores everything): labctl says it
    couldn't confirm the stop, keeps the card busy, and reaps it once it
    does exit."""
    fakes.configure(dd={"hang": True, "ignore_term": "forever"})
    err, took = _fail(fakes, fmt, stall=0.5)
    assert err.kind == writer.STALLED and not err.writer_stopped
    assert "could not be confirmed stopped" in str(err)
    assert writer.BUSY_ADVICE in str(err)
    assert "was stopped" not in str(err)
    assert took < 0.5 + writer.KILL_GRACE_SECONDS + 1
    busy = writer.busy_reason("sdw-1", None)
    assert busy is not None and busy.kind == writer.BUSY
    assert writer.busy_reason(None, str(fakes.card)) is not None
    assert not err.wait_for_writer(timeout=0.2)
    # Its write finally returns (the card was pulled): reaped, card free.
    for pid in fakes.started("dd"):
        os.kill(pid, signal.SIGKILL)
    assert err.wait_for_writer(timeout=10)
    assert writer.busy_reason("sdw-1", str(fakes.card)) is None


@pytest.mark.parametrize("fmt", ["xz", "gz"])
def test_decompressor_that_hangs_is_killed(fakes, fmt):
    tool = "xz" if fmt == "xz" else "gzip"
    fakes.configure(**{tool: {"hang": True}})
    err, took = _fail(fakes, fmt, stall=0.5)
    assert err.kind == writer.STALLED and err.writer_stopped
    assert f"no data from {tool}" in str(err)
    assert fakes.started(tool) and fakes.started("dd")


@pytest.mark.parametrize("fmt", ["xz", "gz"])
def test_decompressor_failing_first_fails_the_flash(fakes, fmt):
    tool = "xz" if fmt == "xz" else "gzip"
    fakes.configure(**{tool: {"fail": True}})
    err, _ = _fail(fakes, fmt)
    assert err.kind == writer.FAILED and err.writer_stopped
    assert f"Flash failed ({tool} couldn't decompress the image)" in str(err)
    assert "Compressed data is corrupt" in str(err)


@pytest.mark.parametrize("fmt", FORMATS)
def test_dd_failing_mid_stream(fakes, fmt):
    fakes.configure(dd={"fail_after": 8192})
    err, _ = _fail(fakes, fmt)
    assert err.kind == writer.FAILED and err.writer_stopped
    assert "Input/output error" in str(err)


def test_slow_but_steady_progress_is_not_a_stall(fakes):
    """A block every 0.15 s, stall window 0.6 s: 16 blocks, ~2.4 s, no stall."""
    fakes.configure(dd={"delay": 0.15})
    assert _write(fakes, "img", stall=0.6) == len(IMAGE)


@pytest.mark.parametrize("fmt", FORMATS)
def test_overall_timeout_stops_a_slow_write(fakes, fmt):
    fakes.configure(dd={"delay": 0.1})
    err, took = _fail(fakes, fmt, timeout=0.6, stall=5)
    assert err.kind == writer.TIMED_OUT and err.writer_stopped
    assert "timed out after 0.6s, and was stopped" in str(err)
    assert took < 0.6 + writer.KILL_GRACE_SECONDS


def test_keyboard_interrupt_stops_the_writer_and_propagates(fakes, monkeypatch):
    fakes.configure(dd={"delay": 0.1})
    real_poll = writer.select.poll
    calls = []

    def poll():
        calls.append(1)
        if len(calls) == 4:
            raise KeyboardInterrupt
        return real_poll()

    monkeypatch.setattr(writer.select, "poll", poll)
    with pytest.raises(KeyboardInterrupt) as info:
        _write(fakes, "xz")
    err = info.value.card_write_error
    assert err.kind == writer.INTERRUPTED and err.writer_stopped
    assert "interrupted (KeyboardInterrupt), and was stopped" in str(err)


def test_exception_between_spawn_and_loop_still_reaps(fakes, monkeypatch):
    """dd and the decompressor are both running when something fails."""
    fakes.configure(dd={"delay": 0.1})

    def boom(fd, blocking):
        raise OSError("boom")

    real_start_dd = writer._Writer.start_dd

    def start_dd(self, block_size):
        real_start_dd(self, block_size)
        monkeypatch.setattr(writer.os, "set_blocking", boom)
        raise OSError("boom")

    monkeypatch.setattr(writer._Writer, "start_dd", start_dd)
    err, _ = _fail(fakes, "gz")
    assert err.kind == writer.FAILED and err.writer_stopped
    assert "OSError: boom" in str(err)


def test_process_about_to_exit_stops_the_write(fakes, monkeypatch):
    fakes.configure(dd={"delay": 0.05})
    timer = threading.Timer(0.5, setattr, (writer, "stopping", "shutting down"))
    timer.start()
    err, _ = _fail(fakes, "img", timeout=30, stall=20, data=bytes(4 << 20))
    timer.join()
    assert err.kind == writer.INTERRUPTED and err.writer_stopped
    assert "interrupted (shutting down)" in str(err)
    spawned = len(fakes.started("sudo"))
    with pytest.raises(writer.CardWriteError, match="nothing was written"):
        _write(fakes, "img")
    assert len(fakes.started("sudo")) == spawned
    assert writer.busy_reason("sdw-1", str(fakes.card)) is None


def test_signal_refused_falls_back_to_end_of_input(fakes, monkeypatch):
    """When sudo ran dd directly (as root), labctl may not signal it:
    closing dd's input still ends it."""
    fakes.configure(dd={"delay": 0.05, "ignore_term": "forever"})
    real = writer._signal

    def refuse(proc, sig):
        if proc.args[0] == "sudo":
            return False
        return real(proc, sig)

    monkeypatch.setattr(writer, "_signal", refuse)
    err, _ = _fail(fakes, "img", timeout=0.3, stall=5)
    assert err.kind == writer.TIMED_OUT and err.writer_stopped


def test_default_timeout_scales_with_size():
    mib = 1024 * 1024
    # never under the old fixed 30 minutes (sparse images expand > 8x)
    assert writer.default_flash_timeout(0, False) == writer.TIMEOUT_FLOOR_SECONDS
    assert writer.default_flash_timeout(100 * mib, True) == 1800
    assert writer.default_flash_timeout(4096 * mib, False) == 600 + 4096
    assert writer.default_flash_timeout(400 * mib, True) == 600 + 3200


def test_progress_parser():
    p = writer._ProgressParser()
    assert p.feed(b"4096 bytes (4.1 kB, 4.0 KiB) copied, 1 s, 4 kB/s\r81")
    assert p.bytes == 4096
    assert p.feed(b"92 bytes (8.2 kB) copied, 2 s\r")
    assert p.bytes == 8192
    assert not p.feed(b"2+0 records in\n2+0 records out\n")
    assert not p.feed(b"dd: error writing '/dev/sdd': Input/output error\n")
    assert p.error_text() == "dd: error writing '/dev/sdd': Input/output error"


# -- sync after file updates -------------------------------------------------


def test_sync_runs(fakes):
    done = writer.run_root_bounded(
        ["sudo", "-n", "sync"], timeout=5, what="sync", busy_keys=("sdw-1",)
    )
    assert done.returncode == 0


def test_sync_that_hangs_is_stopped(fakes):
    fakes.configure(sync={"hang": True})
    start = time.monotonic()
    with pytest.raises(writer.CardWriteError) as info:
        writer.run_root_bounded(
            ["sudo", "-n", "sync"], timeout=0.5, what="sync", busy_keys=("sdw-1",)
        )
    assert info.value.kind == writer.TIMED_OUT and info.value.writer_stopped
    assert "sync didn't finish in 0.5s; it was stopped" in str(info.value)
    assert time.monotonic() - start < 0.5 + writer.KILL_GRACE_SECONDS


def test_sync_that_cant_be_stopped_is_reported_and_reaped_later(fakes):
    # The fake needs time to start and ignore SIGTERM, also on a busy host
    fakes.configure(sync={"hang": True, "ignore_term": True})
    with pytest.raises(writer.CardWriteError) as info:
        writer.run_root_bounded(
            ["sudo", "-n", "sync"], timeout=3, what="sync", busy_keys=("sdw-2",)
        )
    err = info.value
    assert not err.writer_stopped and writer.BUSY_ADVICE in str(err)
    assert writer.busy_reason("sdw-2") is not None
    for pid in fakes.started("sync"):
        os.kill(pid, signal.SIGKILL)
    assert err.wait_for_writer(timeout=10)
    assert writer.busy_reason("sdw-2") is None


def test_run_root_bounded_only_runs_sudo_n():
    with pytest.raises(ValueError):
        writer.run_root_bounded(["sync"], timeout=1, what="sync")


# -- the busy card is refused ------------------------------------------------


def test_switch_refused_while_a_writer_may_be_running():
    from unittest.mock import MagicMock, patch

    from labctl.sdwire import SDWireController

    event = threading.Event()
    writer._mark_busy(("sdw-busy",), "dd writing /dev/sdz", event)
    try:
        ctrl = SDWireController("sdw-busy")
        device = MagicMock(block_dev="/dev/sdz")
        with patch.object(ctrl, "_get_device", return_value=device):
            with pytest.raises(writer.CardBusyError, match="still running"):
                ctrl.switch_to_dut()
            device.switch_dut.assert_not_called()
            event.set()
            ctrl.switch_to_dut()
            device.switch_dut.assert_called_once()
    finally:
        writer._clear_busy(("sdw-busy",), event)


# -- review round 1 ----------------------------------------------------------


def test_dd_exiting_zero_early_is_a_failure(fakes):
    """dd ends without an error before all of the image is written."""
    fakes.configure(dd={"exit_after": 8192})
    err, _ = _fail(fakes, "img")
    assert err.kind == writer.FAILED and err.writer_stopped
    assert "dd exited before the whole image was written" in str(err)


def test_sudo_refusal_says_nothing_was_written(fakes):
    fakes.configure(sudo={"refuse": True})
    err, _ = _fail(fakes, "xz")
    assert err.kind == writer.FAILED and err.writer_stopped
    assert str(err).startswith(
        "Flash failed (dd: sudo: a password is required); nothing was written"
    )
    assert "incomplete" not in str(err)
    assert err.outcome.writer is writer.WriterState.NEVER_RAN


def test_reaper_survives_errors_and_clears_the_card(fakes, monkeypatch):
    """A failing check in the reaper is retried: the card is freed once
    the writer is gone, never left busy for good."""
    fakes.configure(dd={"hang": True, "ignore_term": "forever"})
    err, _ = _fail(fakes, "img", stall=0.3)
    assert not err.writer_stopped
    real = writer.dd_writers_on
    fails = []

    def flaky(dev):
        if len(fails) < 2:
            fails.append(1)
            raise OSError("proc unreadable")
        return real(dev)

    monkeypatch.setattr(writer, "dd_writers_on", flaky)
    for pid in fakes.started("dd"):
        os.kill(pid, signal.SIGKILL)
    assert err.wait_for_writer(timeout=15)
    assert len(fails) == 2
    assert writer.busy_reason("sdw-1", str(fakes.card)) is None


def test_umount_that_hangs_is_bounded(fakes, monkeypatch):
    """host_mount's umount (it flushes the partition first) can't block
    forever either; a stuck one leaves the card busy."""
    from unittest.mock import patch

    from labctl.sdwire import SDWireController

    fakes.configure(umount={"hang": True, "ignore_term": True})
    # Time for the fake to start and ignore SIGTERM, also on a busy host
    monkeypatch.setattr(writer, "SYNC_TIMEOUT_SECONDS", 3)
    ctrl = SDWireController("sdw-um")
    with (
        patch.object(ctrl, "get_block_device", return_value=str(fakes.card)),
        patch("labctl.sdwire.controller.subprocess.run"),  # mount
    ):
        with pytest.raises(writer.CardWriteError) as info:
            with ctrl.host_mount(1, mode="rw", owner_mount=True):
                pass
    err = info.value
    assert "umount of" in str(err) and not err.writer_stopped
    assert writer.busy_reason("sdw-um") is not None
    for pid in fakes.started("umount"):
        os.kill(pid, signal.SIGKILL)
    assert err.wait_for_writer(timeout=10)


def test_fifo_image_is_refused(tmp_path):
    """The write loop reads the image directly: only a regular file."""
    from unittest.mock import patch

    from labctl.sdwire import SDWireController

    fifo = tmp_path / "image.img"
    os.mkfifo(fifo)
    fd = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
    ctrl = SDWireController("s")
    try:
        with (
            patch.object(ctrl, "get_block_device", return_value="/dev/sdx"),
            patch("labctl.sdwire.controller._validate_block_device"),
            patch("labctl.sdwire.controller._validate_image_file"),
            patch("labctl.sdwire.writer.write_image") as write,
        ):
            with pytest.raises(RuntimeError, match="Not a regular file"):
                ctrl.flash_image(str(fifo), image_fd=fd)
        write.assert_not_called()
    finally:
        os.close(fd)


def test_reads_refused_while_a_writer_may_be_running():
    """A card left on the host after an unconfirmed stop isn't mounted or
    probed for reads (sdwire ls/cat/hash/info read it in place)."""
    from unittest.mock import patch

    from labctl.sdwire import SDWireController

    event = threading.Event()
    writer._mark_busy(("/dev/sdq",), "dd writing /dev/sdq", event)
    ctrl = SDWireController("sdw-r")
    with (
        patch.object(ctrl, "get_block_device", return_value="/dev/sdq"),
        patch("labctl.sdwire.controller.subprocess.run") as run,
    ):
        with pytest.raises(writer.CardBusyError):
            with ctrl.host_mount(1):
                pass
        with pytest.raises(writer.CardBusyError):
            ctrl.get_disk_info()
    run.assert_not_called()


def test_deploy_keeps_the_writer_state_and_the_card_on_the_host():
    """boot_test's deploy: an unconfirmed flush isn't switched away from,
    and the caller still sees writer_stopped=False (to hold the claim)."""
    from unittest.mock import MagicMock, patch

    from labctl.sdwire.power_guard import deploy_to_card

    event = threading.Event()
    stuck = writer.CardWriteError(
        "sync didn't finish",
        kind=writer.TIMED_OUT,
        writer_stopped=False,
        writer_exited=event,
    )
    ctrl = MagicMock()
    sbc = MagicMock()
    sbc.name = "pi"

    def write():
        raise stuck

    with (
        patch("labctl.sdwire.power_guard.power_off_before_host_switch"),
        patch("labctl.actuators.runtime.boards_on_plug", return_value=[]),
        patch("labctl.actuators.runtime._left_off", return_value="pi is left off"),
        patch("labctl.sdwire.power_guard.time.sleep"),
    ):
        with pytest.raises(writer.CardWriteError) as info:
            deploy_to_card(MagicMock(), sbc, ctrl, write)
    err = info.value
    assert not err.writer_stopped
    assert "deploy to 'pi' failed: sync didn't finish" in str(err)
    assert "stays on the host" in str(err)
    ctrl.switch_to_dut.assert_not_called()
    event.set()
    assert err.wait_for_writer(timeout=1)


def test_card_busy_while_writing_not_only_after(fakes):
    """In-process callers are refused from the first spawn, during the
    write and the grace wait, not only once the stop is unconfirmed."""
    fakes.configure(dd={"delay": 0.2})
    seen = []
    t = threading.Thread(target=lambda: seen.append(_write(fakes, "img")))
    t.start()
    end = time.monotonic() + 5
    while not fakes.started("dd") and time.monotonic() < end:
        time.sleep(0.02)
    assert writer.busy_reason("sdw-1") is not None
    t.join(30)
    assert seen == [len(IMAGE)]
    assert writer.busy_reason("sdw-1", str(fakes.card)) is None


def test_card_busy_while_sync_runs(fakes):
    fakes.configure(sync={"hang": True})
    t = threading.Thread(
        target=lambda: pytest.raises(
            writer.CardWriteError,
            writer.run_root_bounded,
            ["sudo", "-n", "sync"],
            timeout=1.0,
            what="sync",
            busy_keys=("sdw-s",),
        )
    )
    t.start()
    end = time.monotonic() + 5
    while not fakes.started("sync") and time.monotonic() < end:
        time.sleep(0.02)
    assert writer.busy_reason("sdw-s") is not None
    t.join(30)
    assert writer.busy_reason("sdw-s") is None


# -- review round 3 ----------------------------------------------------------


def test_ctrl_c_during_bounded_sync_is_reraised_with_the_card_state(fakes, monkeypatch):
    """Ctrl-C while `sync`/`umount` runs: stopped, then KeyboardInterrupt
    goes on (not turned into a RuntimeError a caller might act on)."""
    fakes.configure(sync={"hang": True})
    real = subprocess.Popen.communicate
    calls = []

    def communicate(self, *a, **kw):
        if not calls:
            calls.append(1)
            raise KeyboardInterrupt
        return real(self, *a, **kw)

    monkeypatch.setattr(subprocess.Popen, "communicate", communicate)
    with pytest.raises(KeyboardInterrupt) as info:
        writer.run_root_bounded(
            ["sudo", "-n", "sync"], timeout=5, what="sync", busy_keys=("sdw-c",)
        )
    err = info.value.card_write_error
    assert err.kind == writer.INTERRUPTED and err.writer_stopped
    assert "sync was interrupted (KeyboardInterrupt); it was stopped" in str(err)
    assert writer.busy_reason("sdw-c") is None


def test_no_count_from_dd_is_not_reported_as_bytes_written(fakes):
    """dd killed in its first write prints nothing: the message doesn't
    pass off what labctl fed the pipe as written to the card."""
    fakes.configure(dd={"hang": True, "ignore_term": 0.3})
    err, _ = _fail(fakes, "img", stall=0.5)
    assert err.writer_stopped
    assert "before reporting any count" in str(err)
    assert err.bytes_written == 0


def test_second_writer_on_a_busy_card_is_refused_before_spawning(fakes):
    event = threading.Event()
    writer._mark_busy(("sdw-1",), "dd writing /dev/other", event)
    with pytest.raises(writer.CardBusyError, match="still running"):
        _write(fakes, "img")
    assert not fakes.started("sudo")
    event.set()


def test_overlapping_umounts_of_one_card_both_run(fakes):
    """Two reads of one card unmount at once: the second umount isn't
    refused (that would leave its partition mounted), and each clears
    only its own mark."""
    fakes.configure(sync={"delay": 0.5})
    results = []

    def unmount():
        results.append(
            writer.run_root_bounded(
                ["sudo", "-n", "sync"], timeout=10, what="umount", busy_keys=("sdw-o",)
            ).returncode
        )

    threads = [threading.Thread(target=unmount) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert results == [0, 0]
    assert writer.busy_reason("sdw-o") is None
    assert "sdw-o" not in writer._busy


def test_flush_timeout_grows_with_the_bytes_copied():
    assert writer.flush_timeout(0) == writer.SYNC_TIMEOUT_SECONDS
    assert (
        writer.flush_timeout(1500 * 1024 * 1024) == writer.SYNC_TIMEOUT_SECONDS + 1500
    )


# -- leftovers of the last /code-review -------------------------------------


@pytest.mark.parametrize("flag_set", [False, True])
def test_interrupt_while_taking_the_card_leaves_it_free(fakes, monkeypatch, flag_set):
    """A signal right after the card is reserved (before or after the
    flag): nothing was started, and the card isn't left marked busy."""
    real = writer._Writer.reserve

    def reserve(self):
        if flag_set:
            real(self)
        else:
            writer._reserve(self.keys, self.what, self.exited)
        raise KeyboardInterrupt

    monkeypatch.setattr(writer._Writer, "reserve", reserve)
    with pytest.raises(KeyboardInterrupt):
        _write(fakes, "img")
    assert writer.busy_reason("sdw-1", str(fakes.card)) is None
    assert not fakes.started("sudo")


def test_labctl_mounts_of(tmp_path, monkeypatch):
    mounts = tmp_path / "mounts"
    mounts.write_text(
        "/dev/sdz1 /tmp/labctl-sdwire-abc vfat rw 0 0\n"
        "/dev/sdz2 /media/user/rootfs ext4 rw 0 0\n"
        "/dev/sdz12 /tmp/labctl-sdwire-x\\040y ext4 ro 0 0\n"
        "/dev/sdy1 /tmp/labctl-sdwire-other vfat rw 0 0\n"
        "/dev/mmcblk0p1 /tmp/labctl-sdwire-m vfat rw 0 0\n"
    )
    monkeypatch.setattr(writer, "MOUNTS_FILE", str(mounts))
    monkeypatch.setattr(writer, "PROC_DIR", str(tmp_path / "noproc"))
    # only labctl's own mounts, of this card's partitions
    assert writer.labctl_mounts_of("/dev/sdz") == [
        ("/tmp/labctl-sdwire-abc", None),
        ("/tmp/labctl-sdwire-x y", None),
    ]
    assert writer.labctl_mounts_of("/dev/mmcblk0") == [("/tmp/labctl-sdwire-m", None)]
    assert writer.labctl_mounts_of("/dev/sdx") == []
    assert writer.labctl_mounts_of(None) == []
    refusal = writer.mounted_refusal("/dev/sdy")
    assert "still mounted at /tmp/labctl-sdwire-other" in str(refusal)
    assert "`sudo umount /tmp/labctl-sdwire-other`" in str(refusal)
    assert refusal.kind == writer.BUSY
    # Nothing running will end a stale mount: no caller waits for it (a
    # wait would renew the claim for ever).
    assert refusal.writer_stopped
    assert refusal.wait_for_writer(timeout=0) is True


def test_probe_marks_the_card_only_if_it_cant_be_stopped(fakes):
    """A short read-only probe (hold_while_running=False) doesn't mark the
    card busy while it runs; one that can't be confirmed stopped does."""
    fakes.configure(sync={"hang": True, "ignore_term": "forever"})
    seen = {}

    def probe():
        try:
            writer.run_root_bounded(
                ["sudo", "-n", "sync"],
                timeout=0.5,
                what="probe",
                busy_keys=("/dev/sdp",),
                hold_while_running=False,
            )
        except writer.CardWriteError as e:
            seen["err"] = e

    t = threading.Thread(target=probe)
    t.start()
    end = time.monotonic() + 5
    while not fakes.started("sync") and time.monotonic() < end:
        time.sleep(0.02)
    assert writer.busy_reason("/dev/sdp") is None  # running: not marked
    t.join(30)
    assert not seen["err"].writer_stopped
    assert writer.busy_reason("/dev/sdp") is not None  # unconfirmed: marked
    fakes.kill_all()
    assert seen["err"].wait_for_writer(timeout=10)
    assert writer.busy_reason("/dev/sdp") is None


def test_a_sudo_warning_is_not_a_refusal(fakes):
    """sudo warns (unresolvable host) and runs dd, which stalls in its
    first write: dd may have written part of the card, so the message
    mustn't say nothing was written."""
    fakes.configure(sudo={"warn": True}, dd={"hang": True, "ignore_term": 0.3})
    err, _ = _fail(fakes, "img", stall=0.5)
    assert err.writer_stopped
    assert "nothing was written" not in str(err)
    assert "before reporting any count" in str(err)


def test_a_running_unmount_blocks_switches_not_other_reads():
    """Another read's umount within its bound: a switch or write is
    refused, another read's mount isn't. Once it can't be confirmed
    stopped it blocks mounts too."""
    event = threading.Event()
    writer._reserve(("sdw-r",), "umount of /dev/sdr1", event, exclusive=False)
    try:
        assert writer.busy_reason("sdw-r") is not None
        assert writer.busy_reason("sdw-r", lasting_only=True) is None
        writer._make_lasting(("sdw-r",), event)
        assert writer.busy_reason("sdw-r", lasting_only=True) is not None
    finally:
        event.set()
        writer._clear_busy(("sdw-r",), event)


def test_a_mount_left_in_another_labctl_namespace_is_found(tmp_path, monkeypatch):
    """The MCP service runs with PrivateTmp (its own mount namespace): its
    leftover mount is found through its /proc/<pid>/mounts, and the
    refusal says how to unmount it there."""
    (tmp_path / "self").write_text("")
    monkeypatch.setattr(writer, "MOUNTS_FILE", str(tmp_path / "self"))
    proc = tmp_path / "proc"
    for pid, cmd, table in (
        (
            "4242",
            b"/usr/bin/python3\0/usr/bin/labctl\0mcp\0",
            "/dev/sdz1 /tmp/labctl-sdwire-svc vfat rw 0 0\n",
        ),
        ("4343", b"/usr/bin/bash\0", "/dev/sdz1 /tmp/labctl-sdwire-nope vfat rw 0 0\n"),
    ):
        (proc / pid).mkdir(parents=True)
        (proc / pid / "cmdline").write_bytes(cmd)
        (proc / pid / "mounts").write_text(table)
    (proc / "self").mkdir()
    monkeypatch.setattr(writer, "PROC_DIR", str(proc))
    assert writer.labctl_mounts_of("/dev/sdz") == [("/tmp/labctl-sdwire-svc", 4242)]
    refusal = writer.mounted_refusal("/dev/sdz")
    assert "/tmp/labctl-sdwire-svc (labctl process 4242)" in str(refusal)
    assert "`sudo nsenter -t 4242 -m umount /tmp/labctl-sdwire-svc`" in str(refusal)


def test_second_interrupt_while_stopping_a_sync_keeps_the_report(fakes, monkeypatch):
    """Ctrl-C again while a timed-out sync is being stopped: the
    interrupt goes on, carrying what became of the card (not a bare
    KeyboardInterrupt), and the reaper keeps the card busy."""
    fakes.configure(sync={"hang": True, "ignore_term": "forever"})
    real = subprocess.Popen.communicate
    calls = []

    def communicate(self, *a, **kw):
        calls.append(1)
        if len(calls) == 2:
            raise KeyboardInterrupt
        return real(self, *a, **kw)

    monkeypatch.setattr(subprocess.Popen, "communicate", communicate)
    with pytest.raises(KeyboardInterrupt) as info:
        writer.run_root_bounded(
            ["sudo", "-n", "sync"], timeout=0.3, what="sync", busy_keys=("sdw-2",)
        )
    monkeypatch.setattr(subprocess.Popen, "communicate", real)
    err = info.value.card_write_error
    assert err.kind == writer.TIMED_OUT and not err.writer_stopped
    assert "(stopping it was interrupted)" in str(err)
    assert err.outcome.stop_cut_short
    assert err.outcome.writer is writer.WriterState.UNCONFIRMED
    assert writer.busy_reason("sdw-2") is not None
    fakes.kill_all()
    assert err.wait_for_writer(timeout=10)
    assert writer.busy_reason("sdw-2") is None


def test_a_mounted_read_and_a_write_cannot_both_start(fakes):
    """A read's mount hold and a writer's reservation exclude each other
    (checked and taken in one step); reads share."""
    read = threading.Event()
    writer.reserve_shared(("sdw-1", str(fakes.card)), "a read", read)
    other_read = threading.Event()
    writer.reserve_shared(("sdw-1",), "another read", other_read)  # shared
    with pytest.raises(writer.CardBusyError, match="a read is still running"):
        _write(fakes, "img")
    assert not fakes.started("sudo")
    writer.release(("sdw-1", str(fakes.card)), read)
    writer.release(("sdw-1",), other_read)

    hold = threading.Event()
    writer._mark_busy(("sdw-1",), "dd writing /dev/sdz", hold)  # a writer
    with pytest.raises(writer.CardBusyError, match="dd writing /dev/sdz"):
        writer.reserve_shared(("sdw-1",), "a read", threading.Event())
    hold.set()
