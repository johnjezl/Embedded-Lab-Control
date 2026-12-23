"""
Base classes for power controllers.

Defines abstract interface and factory for smart plug implementations.
"""

from abc import ABC, abstractmethod
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import TYPE_CHECKING, Iterator, Optional

if TYPE_CHECKING:
    from labctl.core.models import PlugType, PowerPlug


class PowerState(Enum):
    """Power state values."""

    ON = "on"
    OFF = "off"
    UNKNOWN = "unknown"


class MeteringNotSupportedError(RuntimeError):
    """The plug can't report power: labctl has no metering for its type,
    or the device itself has no energy meter (a Kasa HS103, say).

    A RuntimeError so the controllers' retry loops re-raise it at once
    instead of retrying (no retry gives a plug a meter), and so callers
    that only know RuntimeError still report it; callers that care catch
    it first, to report `not_metering` rather than "read failed".
    """


class PowerOutcomeUnknownError(RuntimeError):
    """A switch command was sent, but whether it took effect isn't known
    (#104, D024). ``state`` is what the outlet read afterwards (UNKNOWN if
    it couldn't be read); a slow device may still act on the command.

    A RuntimeError, so callers that only know RuntimeError report its
    message, which says all this.
    """

    def __init__(self, message: str, state: PowerState = PowerState.UNKNOWN):
        super().__init__(message)
        self.state = state


class PowerOffFailedError(RuntimeError):
    """The power-off of a cycle was sent and not confirmed. The outlet may
    have switched all the same: Tasmota and Shelly controllers report a
    timeout like a refusal."""


_finishing_cycle: ContextVar[bool] = ContextVar("labctl_finishing_cycle", default=False)


def finishing_cycle() -> bool:
    """Whether this is the "on" step of a cycle: giving up on it leaves
    the board off."""
    return _finishing_cycle.get()


@contextmanager
def cycle_step(what: str, step: str) -> Iterator[None]:
    """Around the ``"off"`` and ``"on"`` steps of a power cycle (``what``,
    e.g. "power cycle of 'pi-5'"): a step's error says how far the cycle
    got. Cycles aren't repeated: the second could interrupt a boot."""
    token = _finishing_cycle.set(step == "on")
    try:
        yield
    except RuntimeError as e:
        unknown = isinstance(e, PowerOutcomeUnknownError)
        if step == "on":
            msg = f"{what}: the outlet was switched off, but not confirmed on: {e}"
        elif unknown:
            msg = (
                f"{what} stopped at switching off: it may or may not have "
                f"happened, and the outlet was not switched back on: {e}"
            )
        else:  # nothing was switched
            raise
        if unknown:
            raise PowerOutcomeUnknownError(msg, e.state) from e
        raise RuntimeError(msg) from e
    finally:
        _finishing_cycle.reset(token)


@dataclass(frozen=True)
class PowerReading:
    """One reading from a plug outlet's energy meter (#94).

    It measures at the wall: the board's power supply, its loss, and
    anything else on the same outlet.

    Attributes:
        watts: Real power, W. On a meter that reports power factor this is
            not volts × amps.
        volts: RMS voltage, V, when the meter reports it.
        amps: RMS current, A, when the meter reports it.
        measured_at: When labctl's read completed (aware UTC, labctl's
            clock: the plug's own clock isn't used).
        outlet_on: Whether the outlet's relay is on, when known: 0 W from
            an outlet that is off is not a fault.
    """

    watts: float
    volts: Optional[float]
    amps: Optional[float]
    measured_at: datetime
    outlet_on: Optional[bool] = None


class PowerMeter(ABC):
    """Optional interface for controllers whose plugs can meter power.

    A controller class opts in by subclassing it as well as
    PowerController; tools check ``isinstance(controller, PowerMeter)``
    and report `not_metering` for the others, so a new metering
    backend changes no tool signature. A class that opts in may still
    meet a device without a meter: ``read_power`` then raises
    MeteringNotSupportedError.

    ``read_retries`` is how often a failed read is repeated; the power
    poller sets 0 on its controllers, since it reads again anyway.
    """

    read_retries: int = 1

    @abstractmethod
    def read_power(self) -> PowerReading:
        """Read the outlet's power now.

        Raises:
            MeteringNotSupportedError: the device has no energy meter.
            RuntimeError: the read failed.
        """


class PowerController(ABC):
    """Abstract base class for power controllers."""

    def __init__(self, address: str, plug_index: int = 1, timeout: float = 5.0):
        """
        Initialize power controller.

        Args:
            address: IP address or hostname of the device
            plug_index: Outlet index for multi-relay devices (1-based)
            timeout: Request timeout in seconds
        """
        self.address = address
        self.plug_index = plug_index
        self.timeout = timeout

    @abstractmethod
    def power_on(self) -> bool:
        """
        Turn power on.

        Returns:
            True if successful, False otherwise
        """
        pass

    @abstractmethod
    def power_off(self) -> bool:
        """
        Turn power off.

        Returns:
            True if successful, False otherwise
        """
        pass

    def power_cycle(self, delay: float = 3.0) -> bool:
        """
        Power cycle (off, wait, on).

        Args:
            delay: Seconds to wait between off and on

        Returns:
            True if successful, False otherwise
        """
        import time

        what = f"power cycle of {self.address} [{self.plug_index}]"
        with cycle_step(what, "off"):
            if not self.power_off():
                return False
        time.sleep(delay)
        with cycle_step(what, "on"):
            return self.power_on()

    @abstractmethod
    def get_state(self) -> PowerState:
        """
        Get current power state.

        Returns:
            PowerState enum value
        """
        pass

    @classmethod
    def from_plug(cls, plug: "PowerPlug", timeout: float = 5.0) -> "PowerController":
        """
        Create controller from PowerPlug model.

        Args:
            plug: PowerPlug instance from database
            timeout: Request timeout in seconds

        Returns:
            Appropriate PowerController subclass instance
        """
        return get_controller(
            plug_type=plug.plug_type,
            address=plug.address,
            plug_index=plug.plug_index,
            timeout=timeout,
        )


def get_controller(
    plug_type: "PlugType",
    address: str,
    plug_index: int = 1,
    timeout: float = 5.0,
) -> PowerController:
    """
    Factory function to create appropriate power controller.

    Args:
        plug_type: Type of smart plug (tasmota, kasa, shelly)
        address: IP address or hostname
        plug_index: Outlet index for multi-relay devices
        timeout: Request timeout in seconds

    Returns:
        PowerController subclass instance

    Raises:
        ValueError: If plug_type is not supported
    """
    from labctl.core.models import PlugType

    if plug_type == PlugType.TASMOTA:
        from labctl.power.tasmota import TasmotaController

        return TasmotaController(address, plug_index, timeout)

    elif plug_type == PlugType.KASA:
        from labctl.power.kasa import KasaController

        return KasaController(address, plug_index, timeout)

    elif plug_type == PlugType.SHELLY:
        from labctl.power.shelly import ShellyController

        return ShellyController(address, plug_index, timeout)

    else:
        raise ValueError(f"Unsupported plug type: {plug_type}")
