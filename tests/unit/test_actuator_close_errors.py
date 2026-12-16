"""A relay driver whose close raises after the write (#101): the write is
what happened to the relay, recorded (on the board and on the boards
sharing the channel) and reported as such; the close error is logged."""

import pytest

from labctl.actuators import Transport, runtime
from labctl.actuators.base import WriteOutcome
from labctl.core.models import (
    ChannelState,
    DesiredState,
    DriverName,
    ShapeMode,
)
from tests.unit.test_actuator_runtime import TestDriveThatRaises as _Raises
from tests.unit.test_actuator_runtime import (  # noqa: F401
    _clear_runtime,
    _make_binding,
    lab,
)

_rows = _Raises._rows
_raise_on_write = _Raises._raise_on_write
del _Raises  # only its helpers: pytest must not collect it here

#: Per verb: its action, its action on a sharing board, the final state.
VERBS = {
    "actuate": ("actuate", "actuate", ChannelState.CLOSED),
    "release": ("release", "release_binding", ChannelState.OPEN),
    "press": ("press", "press", ChannelState.OPEN),
    "pre_power": ("pre_power_apply", "pre_power_apply", ChannelState.CLOSED),
}


def _raise_on_close(env, exc):
    def close():
        raise exc

    env.driver.close = close


def _state(env):
    return env.manager.get_actuator_channel(env.actuator.id, 1).last_state


@pytest.fixture(params=VERBS)
def verb(request, lab):  # noqa: F811
    """(run, own action, echoed action, final state), with pi-2 bound to
    the same relay channel through another record of the relay board."""
    m = lab.manager
    other = m.create_sbc(name="pi-2")
    record = m.create_actuator(
        "relay-1b", DriverName.LCUS1_SERIAL, device_path="/dev/ttyUSB-relay-1"
    )
    m.create_binding(
        other.id,
        "reset",
        m.add_actuator_channel(record.id, 1).id,
        shape_mode=ShapeMode.LATCH,
        shape_active=ChannelState.CLOSED,
    )
    press = request.param == "press"
    binding = _make_binding(
        lab,
        shape_mode=ShapeMode.MOMENTARY if press else ShapeMode.LATCH,
        momentary_pulse_ms=50 if press else None,
    )
    if request.param == "pre_power":
        m.update_binding_desired_state(binding.id, DesiredState.ASSERTED)
    run = {
        "actuate": lambda: runtime.actuate_binding(m, binding),
        "release": lambda: runtime.release_binding(m, binding),
        "press": lambda: runtime.press_binding(m, binding, sleep_fn=lambda s: None),
        "pre_power": lambda: runtime.apply_pre_power_bindings(m, lab.sbc),
    }[request.param]
    return (run, *VERBS[request.param])


def _check(env, own, echo, result):
    """One row on the board and one on pi-2, both with ``result``; the
    board's details."""
    (mine,) = [r for r in _rows(env, own) if r[0] == "binding"]
    (theirs,) = [r for r in _rows(env, echo) if r[0] == "sbc"]
    assert mine[2] == result
    assert theirs[1:3] == ("pi-2", result)
    return mine[3]


def test_recorded_as_done(lab, verb, caplog):  # noqa: F811
    run, own, echo, state = verb
    _raise_on_close(lab, OSError("port vanished"))
    run()  # reported as done
    details = _check(lab, own, echo, "ok")
    assert "error" not in details and "left_in_state" not in details
    assert _state(lab) is state
    assert "'relay-1' failed: port vanished" in caplog.text


def test_interrupted_while_closing(lab, verb):  # noqa: F811
    """Ctrl+C still stops the caller, after the write is recorded."""
    run, own, echo, state = verb
    _raise_on_close(lab, KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        run()
    _check(lab, own, echo, "ok")
    assert _state(lab) is state


def test_write_that_raised_is_still_the_failure(lab, verb):  # noqa: F811
    run, own, echo, _ = verb
    _raise_on_write(lab, OSError("write failed"))
    _raise_on_close(lab, OSError("port vanished"))
    with pytest.raises(OSError, match="write failed"):
        run()
    assert _check(lab, own, echo, "error")["error"] == "write failed"
    assert _state(lab) is None


def test_write_that_returned_a_failure_is_still_one(lab, verb):  # noqa: F811
    run, own, echo, _ = verb
    lab.driver.next_write_outcome = WriteOutcome.DEVICE_GONE
    _raise_on_close(lab, OSError("port vanished"))
    gone = WriteOutcome.DEVICE_GONE.value
    with pytest.raises(runtime.ActuationError, match=gone):
        run()
    assert gone in _check(lab, own, echo, "error")["error"]
    assert _state(lab) is None


def test_press_left_asserted_keeps_left_in_state(lab):  # noqa: F811
    binding = _make_binding(lab, shape_mode=ShapeMode.MOMENTARY, momentary_pulse_ms=50)
    _raise_on_write(lab, OSError("gone"), on_call=2)
    _raise_on_close(lab, OSError("port vanished"))
    with pytest.raises(OSError, match="gone"):
        runtime.press_binding(lab.manager, binding, sleep_fn=lambda s: None)
    ((_, _, result, details),) = _rows(lab, "press")
    assert (result, details["left_in_state"]) == ("error", "closed")
    assert _state(lab) is ChannelState.CLOSED


def _drive_raw(env):
    return runtime.drive_raw(
        env.manager,
        env.driver,
        Transport(device_path=env.actuator.device_path),
        env.actuator,
        env.channel,
        ChannelState.CLOSED,
    )


def test_raw_set(lab, caplog):  # noqa: F811
    _raise_on_close(lab, OSError("port vanished"))
    assert _drive_raw(lab) is WriteOutcome.OK  # the caller records it
    assert _rows(lab, "actuator_set") == []
    assert "port vanished" in caplog.text


@pytest.mark.parametrize(
    "outcome, result, state",
    [
        (WriteOutcome.OK, "ok", ChannelState.CLOSED),
        (WriteOutcome.WRITE_FAILED, "error", None),
    ],
)
def test_raw_set_interrupted_while_closing(lab, outcome, result, state):  # noqa: F811
    lab.driver.next_write_outcome = outcome
    _raise_on_close(lab, KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        _drive_raw(lab)
    assert [r[2] for r in _rows(lab, "actuator_set")] == [result]
    assert _state(lab) is state


def test_raw_set_write_error_wins(lab):  # noqa: F811
    _raise_on_write(lab, OSError("write failed"))
    _raise_on_close(lab, OSError("port vanished"))
    with pytest.raises(OSError, match="write failed"):
        _drive_raw(lab)
    assert [r[2] for r in _rows(lab, "actuator_set")] == ["error"]
