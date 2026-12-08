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


def read_sbc_power(manager: "ResourceManager", sbc: "SBC") -> dict[str, Any]:
    """Read the power at ``sbc``'s plug outlet now.

    Returns the reading as a dict (see :func:`reading_payload`).

    Raises:
        NoPowerPlugError: the SBC has no power plug.
        MeteringNotSupportedError: labctl can't meter this plug type, or the
            device has no energy meter.
        ValueError: the plug type isn't supported at all.
        RuntimeError: the read failed.
    """
    plug = sbc.power_plug
    if plug is None:
        raise NoPowerPlugError(f"No power plug assigned to '{sbc.name}'")
    controller = PowerController.from_plug(plug)
    if not isinstance(controller, PowerMeter):
        raise MeteringNotSupportedError(
            f"labctl can't read power from {plug.plug_type.value} plugs, "
            f"so it can't meter '{sbc.name}'"
        )
    reading = controller.read_power()
    sharing = sorted(manager.hardware_sharers(sbc.name).get("plug", set()))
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
