"""
Power readings for SBCs (#94): one shape for every surface.

The MCP ``power_read`` tool, ``labctl power read`` and
``GET /api/sbcs/<name>/power/reading`` all call :func:`read_sbc_power`,
so they report the same fields and the same errors.

Readings are taken at the wall, through the plug outlet the board is
on: they include the power supply's loss, and every board (or other
load) on that outlet.
"""

from typing import TYPE_CHECKING, Any

from labctl.core import timeutil
from labctl.extras import BrokenExtraError, MissingExtraError
from labctl.power.base import (
    MeteringNotSupportedError,
    PowerController,
    PowerMeter,
    PowerReading,
)

if TYPE_CHECKING:
    from labctl.core.manager import ResourceManager
    from labctl.core.models import SBC


class NoPowerPlugError(ValueError):
    """The SBC has no power plug assigned."""


class PowerReadError(RuntimeError):
    """The plug's read failed: it didn't answer, refused, or answered
    something that isn't a reading. Raised only around the hardware read,
    so labctl's own faults stay ``internal_error``."""


def error_code(exc: BaseException) -> tuple[str, int]:
    """The error code and HTTP status for a failed reading, the same on
    every surface (MCP ``error``, REST ``code``, CLI ``--json``).

    - ``no_power_plug`` (400): the board has no plug.
    - ``not_metering`` (409): labctl can't read this plug type, or the
      device has no energy meter.
    - ``missing_extra`` (500): the plug's library isn't installed, or is
      broken (the ``[kasa]`` extra); a server fault, not the plug's.
    - ``read_failed`` (502): the plug didn't answer, or refused
      (:class:`PowerReadError`).
    - ``invalid_window`` (400): a ``power_samples`` window or a
      ``power_watch`` length that can't be used.
    - ``no_poller`` (503): no power poller is running, and the window has
      no readings.
    - ``internal_error`` (500): anything else, labctl's own faults
      included.
    """
    from labctl.power.samples import InvalidWindowError, NoPollerError

    if isinstance(exc, NoPowerPlugError):
        return "no_power_plug", 400
    if isinstance(exc, MeteringNotSupportedError):
        return "not_metering", 409
    if isinstance(exc, (MissingExtraError, BrokenExtraError)):
        return "missing_extra", 500
    if isinstance(exc, PowerReadError):
        return "read_failed", 502
    if isinstance(exc, InvalidWindowError):
        return "invalid_window", 400
    if isinstance(exc, NoPollerError):
        return "no_poller", 503
    return "internal_error", 500


def read_sbc_power(manager: "ResourceManager", sbc: "SBC") -> dict[str, Any]:
    """Read the power at ``sbc``'s plug outlet now.

    Returns the reading as a dict (see :func:`reading_payload`).

    Raises:
        NoPowerPlugError: the SBC has no power plug.
        MeteringNotSupportedError: labctl can't meter this plug type (or
            doesn't know it), or the device has no energy meter.
        MissingExtraError, BrokenExtraError: the plug's library is missing.
        PowerReadError: the read failed.

    :func:`error_code` gives each its code.
    """
    plug = sbc.power_plug
    if plug is None:
        raise NoPowerPlugError(f"No power plug assigned to '{sbc.name}'")
    try:
        controller = PowerController.from_plug(plug)
    except ValueError as e:  # a plug type labctl doesn't know at all
        raise MeteringNotSupportedError(
            f"labctl can't read power from the plug of '{sbc.name}': {e}"
        ) from e
    if not isinstance(controller, PowerMeter):
        raise MeteringNotSupportedError(
            f"labctl can't read power from {plug.plug_type.value} plugs, "
            f"so it can't meter '{sbc.name}'"
        )
    # Looked up before the read, so a database fault can't discard a
    # reading the plug gave. Only the plug outlet matters here
    # (hardware_sharers would also look up SDWire, serial and relays).
    sharers = manager.sbcs_sharing_hardware(
        plug=(plug.plug_type.value, plug.address, plug.plug_index)
    )
    sharing = sorted(set(sharers) - {sbc.name})
    try:
        reading = controller.read_power()
    except (MeteringNotSupportedError, MissingExtraError, BrokenExtraError):
        raise
    except (RuntimeError, ValueError) as e:
        raise PowerReadError(str(e)) from e
    return reading_payload(sbc, reading, outlet_shared_with=sharing)


def reading_payload(
    sbc: "SBC", reading: PowerReading, outlet_shared_with: list[str] | None = None
) -> dict[str, Any]:
    """The reading as returned to callers.

    ``server_time`` is labctl's clock when the result was built. Agents
    bracket a workload with it (read it just before and just after), so
    a window is in the same clock as the readings' ``measured_at``
    whatever machine the agent runs on.
    """
    plug = sbc.power_plug
    payload: dict[str, Any] = {
        "sbc_name": sbc.name,
        "watts": reading.watts,
        "volts": reading.volts,
        "amps": reading.amps,
        "outlet_on": reading.outlet_on,
        "measured_at": timeutil.iso(reading.measured_at),
        "server_time": timeutil.iso(timeutil.now()),
        "plug": {
            "type": plug.plug_type.value,
            "address": plug.address,
            "index": plug.plug_index,
        },
    }
    if outlet_shared_with:
        # The meter sees the whole outlet: these boards are in the reading.
        payload["outlet_shared_with"] = outlet_shared_with
    return payload
