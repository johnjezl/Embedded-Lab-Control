"""USB recovery mode, seen from the lab host (#72, D038).

A board in USB recovery (Jetson: USB Force Recovery) shows up on the host
as a USB device of its boot ROM. Boards of one module type all show the
same VID:PID, so what tells them apart is the physical port:
``SBC.recovery_usb_path``, a sysfs port path such as ``1-5``.

Read-only: this module reads sysfs, the database and the plug's state.
"""

from __future__ import annotations

import errno
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Optional

from labctl.core import timeutil
from labctl.core.manager import plug_outlet_key

SYSFS_USB_DEVICES = Path("/sys/bus/usb/devices")

NVIDIA_VID = "0955"
#: What a board without its own ``recovery_usb_vid_pid`` is matched with.
DEFAULT_VID_PID = f"{NVIDIA_VID}:*"
#: The product string of a Tegra boot ROM in recovery. L4T's own USB gadget
#: (0955:7020, a booted Jetson) has NVIDIA's VID too, but not this.
APX_PRODUCT = "APX"

VERIFY_TIMEOUT_SECONDS = 10.0
VERIFY_POLL_SECONDS = 0.5
#: How long after power-on a missing recovery device isn't a mismatch yet.
SETTLE_SECONDS = VERIFY_TIMEOUT_SECONDS

_USB_PATH = re.compile(r"[1-9][0-9]{0,2}-[1-9][0-9]{0,2}(\.[1-9][0-9]{0,2})*")
_ROOT_HUB = re.compile(r"usb[1-9][0-9]*")
_VID_PID = re.compile(r"([0-9a-f]{4}):([0-9a-f]{4}|\*)")


class RecoveryVerifyError(Exception):
    """The board's recovery device can't be, or wasn't, seen on USB."""


def validate_usb_path(value) -> str:
    """``value`` if it is a sysfs USB port path, else ValueError."""
    if not isinstance(value, str) or not _USB_PATH.fullmatch(value):
        raise ValueError(
            "recovery_usb_path must be a USB port path such as '1-5' (bus 1, "
            "port 5), or '1-2.3' (through a hub), not "
            f"{value!r}: the name of the device's directory in "
            f"{SYSFS_USB_DEVICES}, not a serial number or a full path"
        )
    return value


def validate_vid_pid(value) -> str:
    """``value`` as a lower-case ``VID:PID`` filter, else ValueError. The
    PID may be ``*`` for NVIDIA only: labctl knows how to tell NVIDIA's
    recovery devices from its others (:func:`matches`)."""
    match = _VID_PID.fullmatch(value.lower()) if isinstance(value, str) else None
    if match is None:
        raise ValueError(
            "recovery_usb_vid_pid must be VID:PID, four hex digits each, such "
            f"as '0955:7523', or {DEFAULT_VID_PID!r} for any NVIDIA recovery "
            f"device, not {value!r}"
        )
    if match[2] == "*" and match[1] != NVIDIA_VID:
        raise ValueError(
            f"recovery_usb_vid_pid {value!r}: only NVIDIA's VID "
            f"({DEFAULT_VID_PID}) can go without a PID; give the PID the "
            "board has in recovery"
        )
    return match[0]


@dataclass(frozen=True)
class UsbDevice:
    """One device in sysfs. An attribute that can't be read is None."""

    path: str  # its port path; "usb1" for a root hub
    vid: Optional[str] = None
    pid: Optional[str] = None
    product: Optional[str] = None
    ports: Optional[int] = None  # how many ports it has, for a hub

    @property
    def vid_pid(self) -> str:
        return f"{self.vid or '????'}:{self.pid or '????'}"

    def to_dict(self) -> dict:
        return {
            "usb_path": self.path,
            "vid": self.vid,
            "pid": self.pid,
            "product": self.product,
        }


def scan_usb(root: Optional[Path] = None) -> dict[str, UsbDevice]:
    """The USB devices in the sysfs directory ``root`` (default
    :data:`SYSFS_USB_DEVICES`), by port path. A device unplugged during the
    scan is left out. OSError when ``root`` itself can't be read."""
    root = Path(root or SYSFS_USB_DEVICES)
    devices = {}
    for entry in root.iterdir():
        name = entry.name
        # The rest are interfaces ("1-5:1.0").
        if not (_USB_PATH.fullmatch(name) or _ROOT_HUB.fullmatch(name)):
            continue
        device = _read_device(entry)
        if device is not None:
            devices[name] = device
    return devices


def _read_device(entry: Path) -> Optional[UsbDevice]:
    """The device in directory ``entry``, None if it has been unplugged. If
    another one takes its place while it is read (then the directory is a
    new one), that one is read; if that keeps happening, or the directory
    can't be looked at to tell, there is a device but it isn't known which."""
    for _ in range(3):
        directory = _inode(entry)
        vid = _attribute(entry, "idVendor")
        pid = _attribute(entry, "idProduct")
        product = _attribute(entry, "product")
        ports = _attribute(entry, "maxchild")
        after = _inode(entry)
        if after is None:
            return None
        if after == directory and after != -1:
            return UsbDevice(
                path=entry.name,
                vid=vid.lower() if vid else None,
                pid=pid.lower() if pid else None,
                product=product,
                ports=int(ports) if ports and ports.isdecimal() else None,
            )
    return UsbDevice(path=entry.name)


def _inode(entry: Path) -> Optional[int]:
    """None when there is no such directory, -1 when it can't be read."""
    try:
        return entry.stat().st_ino
    except OSError as e:
        return None if e.errno in (errno.ENOENT, errno.ENODEV) else -1


def _attribute(entry: Path, name: str) -> Optional[str]:
    try:
        return (entry / name).read_text(errors="replace").strip() or None
    except OSError:
        return None


def port_exists(path: str, devices: dict[str, UsbDevice]) -> bool:
    """Whether the host has the port ``path`` (with a device in it or not):
    its hub is there and has that many ports."""
    if path in devices:
        return True
    if "." in path:
        hub, _, port = path.rpartition(".")
    else:
        bus, _, port = path.partition("-")
        hub = f"usb{bus}"
    parent = devices.get(hub)
    if parent is None:
        return False
    # An unreadable count doesn't prove the port is missing.
    return parent.ports is None or int(port) <= parent.ports


def matches(vid_pid: str, device: UsbDevice) -> Optional[bool]:
    """Whether ``device`` is the recovery device the filter ``vid_pid``
    describes; None when an attribute needed to tell can't be read. VID and
    PID both count: the lab's LCUS-1 relays (1a86:7523) have the PID of an
    Orin Nano 8 GB in recovery (0955:7523)."""
    vid, _, pid = vid_pid.partition(":")
    if device.vid is None:
        return None
    if device.vid != vid:
        return False
    if pid != "*":
        return None if device.pid is None else device.pid == pid
    # Any NVIDIA PID: a booted L4T has NVIDIA's VID too (its USB gadget).
    if device.product is None:
        return None
    return device.product.upper() == APX_PRODUCT


def board_filter(sbc) -> str:
    return sbc.recovery_usb_vid_pid or DEFAULT_VID_PID


@dataclass(frozen=True)
class _Strap:
    """The recovery strap: ``state`` is ``asserted`` or ``released``, from
    the last write labctl made to the relay (then ``relay`` is its contact
    and ``set_at`` when), or from the binding's desired state when it has
    made none. All None without a binding."""

    state: Optional[str] = None
    relay: Optional[str] = None
    set_at: Optional[datetime] = None


def _strap(manager, sbc) -> _Strap:
    from labctl.actuators.runtime import ActuationError, binding_status

    binding = manager.get_binding_by_target(sbc.id, "recovery_mode")
    if binding is None:
        return _Strap()
    try:
        channel = binding_status(manager, binding)["channel"]
    except ActuationError:  # its relay was removed since, and it with it
        return _Strap()
    relay = channel["last_state"]
    if relay is None:
        return _Strap(binding.desired_state.value)
    active = relay == binding.shape_active.value
    return _Strap(
        "asserted" if active else "released",
        relay,
        timeutil.from_db(channel["last_changed_at"]),
    )


def _power(plug) -> tuple[Optional[str], Optional[str]]:
    """The plug's state (None without a plug) and why it can't be read."""
    from labctl.power import PowerController

    if not plug:
        return None, None
    try:
        state = PowerController.from_plug(plug).get_state()
        return state.value, None
    except Exception as e:  # noqa: BLE001 - the USB side is still worth having
        return "unknown", str(e)


@dataclass(frozen=True)
class _Recorded:
    """What labctl has recorded about a board that recovery_status combines
    with what it reads from the plug and from USB."""

    usb_path: Optional[str]
    vid_pid: str
    outlet: Optional[tuple]
    plug: object = field(compare=False)  # ``outlet``, to read its state
    strap: _Strap
    on_at: Optional[datetime]  # its outlet's last power-on
    off_at: Optional[datetime]  # its outlet's last power-off, if still off

    @classmethod
    def read(cls, manager, sbc) -> Optional["_Recorded"]:
        """None when the board has been removed."""
        sbc = manager.get_sbc(sbc.id)
        if sbc is None:
            return None
        plug = sbc.power_plug
        return cls(
            usb_path=sbc.recovery_usb_path,
            vid_pid=board_filter(sbc),
            outlet=plug_outlet_key(plug) if plug else None,
            plug=plug,
            strap=_strap(manager, sbc),
            on_at=manager.outlet_last_on(plug) if plug else None,
            off_at=manager.outlet_off_pending(plug) if plug else None,
        )

    def seconds_strapped(self) -> Optional[float]:
        """Seconds since labctl switched the board on with its strap
        asserted. None if it didn't, as far as it knows: a strap set after
        the power-on wasn't there for the board to read.

        The relay's time is of its last write, to the second, so a strap set
        in the second of the power-on counts as in time (enter_recovery sets
        it right before), and one written again since doesn't. It only
        decides how soon a missing device is a warning."""
        set_at = self.strap.set_at
        if self.strap.state != "asserted" or not (set_at and self.on_at):
            return None
        if set_at > self.on_at:
            return None
        return (timeutil.now() - self.on_at).total_seconds()


def _read_together(manager, sbc, sysfs_root):
    """``(recorded, power, power_error, devices, usb_error, steady)``.

    The plug can take seconds to answer, and nothing keeps another call from
    switching the board, its strap or its port meanwhile (no lock is held).
    So what is recorded is read before and after, and all of it again if it
    changed. ``steady`` is False if it kept changing."""
    steady = False
    before = _Recorded.read(manager, sbc)
    for _ in range(3):
        power, power_error = _power(before.plug if before else None)
        devices, usb_error = {}, None
        try:
            devices = scan_usb(sysfs_root)
        except OSError as e:
            usb_error = e
        after = _Recorded.read(manager, sbc)
        if after == before:
            steady = True
            break
        before = after
    recorded = before or _Recorded(
        None, DEFAULT_VID_PID, None, None, _Strap(), None, None
    )
    return recorded, power, power_error, devices, usb_error, steady


def recovery_status(manager, sbc, *, sysfs_root: Optional[Path] = None) -> dict:
    """Whether ``sbc`` is in USB recovery mode, and what doesn't add up.

    ``in_recovery`` is None when that can't be told; ``state`` says why
    (docs/MCP_SERVER.md lists the values), ``message`` in words.
    ``warnings`` are mismatches, each with a ``code`` and a ``message``.
    """
    recorded, power, power_error, devices, error, steady = _read_together(
        manager, sbc, sysfs_root
    )
    path, wanted, strap = recorded.usb_path, recorded.vid_pid, recorded.strap.state
    warnings: list[dict] = []

    def warn(code: str, message: str) -> None:
        warnings.append({"code": code, "message": message})

    device = devices.get(path) if path else None

    in_recovery: Optional[bool] = None
    if not steady:
        state, device = "changing", None
        # What was read may be of another outlet.
        power, power_error = "unknown", None
        message = (
            f"unknown: {sbc.name}'s port, strap or power kept changing while "
            "it was looked at (another labctl call is switching it). Ask again"
        )
    elif not path:
        state = "not_configured"
        message = (
            f"unknown: {sbc.name} has no recovery_usb_path. Set it to the port "
            "its recovery USB cable is in (labctl edit --recovery-usb-path, "
            "MCP update_sbc)"
        )
    elif error is not None:
        state = "usb_unreadable"
        message = f"unknown: can't read the host's USB devices: {error}"
    elif device is None and not port_exists(path, devices):
        state = "path_not_present"
        message = (
            f"no cable / path not present: this host has no USB port {path} "
            "now. Check recovery_usb_path, and the hub if it goes through one"
        )
    elif device is None:
        state = "no_device"
        in_recovery = False
        message = (
            f"no USB device at {path}: the board is not in recovery, or its "
            "recovery port isn't cabled to this host"
        )
    else:
        in_recovery = matches(wanted, device)
        found = f"{device.vid_pid} ({device.product or 'no product string'})"
        if in_recovery:
            state = "in_recovery"
            message = f"in recovery: {found} at {path}"
        elif in_recovery is None:
            state = "device_unreadable"
            message = (
                f"unknown: the device at {path}, {found}, can't be identified "
                f"as {wanted}: an attribute is missing or can't be read. If "
                "the board has no product string in recovery, set "
                "recovery_usb_vid_pid to its exact VID:PID"
            )
        elif device.vid == NVIDIA_VID and wanted == DEFAULT_VID_PID:
            state = "not_apx"
            message = (
                f"not in recovery: the NVIDIA device at {path}, {found}, is "
                f"not a recovery ({APX_PRODUCT}) device; a booted L4T shows "
                "one like it"
            )
        else:
            state = "other_device"
            message = (
                f"not in recovery: the device at {path} is {found}, which "
                f"doesn't match {wanted}. Check that recovery_usb_path is the "
                "board's port"
            )

    no_apx = steady and path and error is None and in_recovery is not True
    if (
        no_apx
        and state != "device_unreadable"
        and strap == "asserted"
        and power == "on"
    ):
        seconds_on = recorded.seconds_strapped()
        # (Negative: the clock was set back.)
        if seconds_on is not None and 0 <= seconds_on < SETTLE_SECONDS:
            message += (
                f". It was switched on {seconds_on:.0f} s ago with its strap "
                "asserted, and may still appear: ask again in "
                f"{SETTLE_SECONDS:.0f} s"
            )
        else:
            warn(
                "strap_asserted_no_apx",
                "the recovery strap is asserted and power is on, but there is "
                f"no recovery device at {path}. The board reads its strap at "
                "power-on: it was strapped later, hung, ignored the strap, or "
                "isn't cabled to this port",
            )
    if in_recovery and strap == "released":
        warn(
            "apx_strap_released",
            "the board is in recovery although its strap is released: it "
            "stays there until its next power cycle (exit_recovery), or "
            "something else put it there",
        )
    # Not from a scan older than the ports it would be compared with.
    unregistered = _unregistered(manager, devices, wanted) if steady else []
    for found in unregistered:
        warn(
            "unregistered_apx",
            f"a recovery device, {found.vid_pid}, is at {found.path}, which no "
            "board has as its recovery_usb_path",
        )

    result = {
        "sbc_name": sbc.name,
        "in_recovery": in_recovery,
        "state": state,
        "message": message,
        "usb_path": path,
        "vid_pid_filter": wanted,
        "vid": device.vid if device else None,
        "pid": device.pid if device else None,
        "product": device.product if device else None,
        "strap": strap,
        "strap_relay": recorded.strap.relay,
        "power": power,
        "warnings": warnings,
        "unregistered_devices": [d.to_dict() for d in unregistered],
    }
    if power_error:
        result["power_error"] = power_error
    return result


def _unregistered(manager, devices, wanted: str) -> list[UsbDevice]:
    """Recovery devices (NVIDIA's, or what any board's filter describes) at
    a port that is no board's."""
    boards = manager.list_sbcs()
    paths = {b.recovery_usb_path for b in boards}
    filters = {DEFAULT_VID_PID, wanted} | {board_filter(b) for b in boards}
    return [
        d
        for path, d in sorted(devices.items())
        if path not in paths and any(matches(f, d) for f in filters)
    ]


def require_usb_path(sbc) -> None:
    """Before a verified enter_recovery touches the board: without a port
    there is nothing to look for."""
    if not sbc.recovery_usb_path:
        raise RecoveryVerifyError(
            f"verify needs {sbc.name}'s recovery_usb_path (labctl edit "
            "--recovery-usb-path, MCP update_sbc). Nothing was switched"
        )


def wait_for_recovery(
    manager,
    sbc,
    *,
    timeout: float = VERIFY_TIMEOUT_SECONDS,
    sysfs_root: Optional[Path] = None,
) -> UsbDevice:
    """Wait for ``sbc``'s recovery device after enter_recovery and return
    it. RecoveryVerifyError, with the state the board is left in, when it
    hasn't been identified after ``timeout`` seconds, or when the board's
    port was changed meanwhile (what is at the old one may be another
    board). Only reads: the caller must not hold the MCP server's hardware
    lock meanwhile (D030)."""
    require_usb_path(sbc)
    wanted = board_filter(sbc)
    deadline = time.monotonic() + timeout
    while True:
        try:
            device = scan_usb(sysfs_root).get(sbc.recovery_usb_path)
        except OSError:
            device = None  # said by recovery_status below
        if device is not None and matches(wanted, device):
            _check_same_port(manager, sbc)
            return device
        left = deadline - time.monotonic()
        if left <= 0:
            break
        time.sleep(min(VERIFY_POLL_SECONDS, left))

    _check_same_port(manager, sbc)
    # What the board is left in, read now: another call may have changed it.
    status = recovery_status(manager, sbc, sysfs_root=sysfs_root)
    relay = status["strap_relay"]
    contact = f" (relay {relay})" if relay else ""
    if status["state"] == "device_unreadable":
        failure = (
            f"the device at {sbc.recovery_usb_path} could not be identified as "
            f"a recovery device ({wanted})"
        )
    else:
        failure = f"no recovery device ({wanted}) appeared at {sbc.recovery_usb_path}"
    raise RecoveryVerifyError(
        f"{failure} within {timeout:g} s. {sbc.name} was power-cycled into "
        f"recovery and is left as it is: strap "
        f"{status['strap'] or 'unknown'}{contact}, power "
        f"{status['power'] or 'unknown'}. Now: {status['message']}. "
        "exit_recovery releases the strap and boots it normally"
    )


def _check_same_port(manager, sbc) -> None:
    """RecoveryVerifyError if the board's port or filter isn't what it was
    when the wait began."""
    now = manager.get_sbc(sbc.id)
    if now is None or (now.recovery_usb_path, board_filter(now)) != (
        sbc.recovery_usb_path,
        board_filter(sbc),
    ):
        raise RecoveryVerifyError(
            f"{sbc.name}'s recovery USB port settings were changed while "
            f"waiting for it at {sbc.recovery_usb_path}, so whether it is in "
            "recovery isn't known. It was power-cycled into recovery and is "
            "left as it is; recovery_status says how it looks now"
        )
