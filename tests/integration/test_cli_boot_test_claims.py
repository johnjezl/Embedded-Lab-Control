"""CLI boot-test keeps the user's own claim alive and stops between runs
once it is lost or someone else claims the board (issue #2)."""

from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from labctl.cli import _cli_session_id, main
from labctl.core.manager import ResourceManager
from labctl.core.models import PlugType, PortType


@pytest.fixture
def lab(tmp_path):
    db_path = tmp_path / "labctl.db"
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        f"database_path: {db_path}\n"
        "claims:\n"
        "  enabled: true\n"
        "  grace_period_seconds: 0\n"
    )
    from labctl.core.manager import get_manager

    manager = get_manager(db_path)
    sbc = manager.create_sbc(name="pi-c", project="test")
    manager.assign_power_plug(sbc.id, PlugType.TASMOTA, "10.0.0.6", 1)
    manager.assign_serial_port(
        sbc_id=sbc.id,
        port_type=PortType.CONSOLE,
        device_path="/dev/lab/pi-c",
        tcp_port=4100,
    )
    runner = CliRunner()

    def run(*args):
        return runner.invoke(main, ["-c", str(config_path), *args])

    return run, manager


def _claim(manager, session_id, agent):
    manager.claim_sbc(
        sbc_name="pi-c",
        agent_name=agent,
        session_id=session_id,
        session_kind="cli" if session_id.startswith("cli-") else "mcp-http",
        duration_seconds=600,
        reason="r",
    )


@pytest.fixture
def hardware():
    """No real plug or console: cycles and captures are mocked."""
    from labctl.serial.capture import CaptureResult

    cycle = MagicMock(return_value=True)
    capture = MagicMock(
        return_value=CaptureResult(
            output="login", lines=1, pattern_matched=True, elapsed_seconds=1.0
        )
    )
    with (
        patch("labctl.actuators.runtime.power_cycle_with_bindings", cycle),
        patch("labctl.power.PowerController.from_plug"),
        patch("labctl.serial.boot_test.capture_serial_output", capture),
        patch("labctl.serial.boot_test.time.sleep"),
    ):
        yield cycle, capture


ARGS = ("boot-test", "pi-c", "-e", "login", "--no-deploy", "-r", "3", "--yes")


def test_heartbeats_the_users_own_claim(lab, hardware):
    run, manager = lab
    cycle, _ = hardware
    _claim(manager, _cli_session_id(), "me")
    touched = []
    real = ResourceManager.heartbeat_held_claim

    def heartbeat(self, sbc_name, actor, **kwargs):
        touched.append(actor.session_id)
        return real(self, sbc_name, actor, **kwargs)

    with patch.object(ResourceManager, "heartbeat_held_claim", heartbeat):
        result = run(*ARGS)
    assert result.exit_code == 0, result.output
    assert "3/3" in result.output
    assert cycle.call_count == 3
    assert touched.count(_cli_session_id()) >= 3


def test_stops_when_the_users_claim_is_lost(lab, hardware):
    run, manager = lab
    cycle, capture = hardware
    _claim(manager, _cli_session_id(), "me")

    def lose(**kwargs):
        manager.force_release_claim("pi-c", reason="needed it")
        return capture.return_value

    capture.side_effect = lose
    result = run(*ARGS)
    assert result.exit_code == 1, result.output
    assert cycle.call_count == 1
    assert "STOPPED after 1 of 3 runs" in result.output
    assert "no longer held" in result.output


def test_stops_when_someone_else_claims_it_mid_test(lab, hardware):
    run, manager = lab
    cycle, capture = hardware

    def other_claims(**kwargs):
        _claim(manager, "mcp-http:1:agent-x", "agent-x")
        return capture.return_value

    capture.side_effect = other_claims
    result = run(*ARGS)
    assert result.exit_code == 1, result.output
    assert cycle.call_count == 1
    assert "now claimed by 'agent-x'" in result.output


def test_override_claim_runs_to_the_end(lab, hardware):
    """--override-claim started it over someone else's claim: that claim
    doesn't stop it between runs."""
    run, manager = lab
    cycle, _ = hardware
    _claim(manager, "mcp-http:1:agent-x", "agent-x")
    result = run(*ARGS, "--override-claim")
    assert result.exit_code == 0, result.output
    assert cycle.call_count == 3
    assert "STOPPED" not in result.output


def test_without_a_claim_unchanged(lab, hardware):
    run, manager = lab
    cycle, _ = hardware
    result = run(*ARGS)
    assert result.exit_code == 0, result.output
    assert cycle.call_count == 3
    assert manager.get_open_claim("pi-c") is None


def test_override_claim_still_stops_for_a_new_claim(lab, hardware):
    """--override-claim covers only the claims overridden at the start: a
    claim someone takes on a board sharing the hardware mid-test stops it."""
    run, manager = lab
    cycle, capture = hardware
    _claim(manager, "mcp-http:1:agent-x", "agent-x")
    sharer = manager.create_sbc(name="pi-d", project="test")
    manager.assign_power_plug(sharer.id, PlugType.TASMOTA, "10.0.0.6", 1)

    def claim_sharer(**kwargs):
        if manager.get_active_claim("pi-d") is None:
            manager.claim_sbc(
                sbc_name="pi-d",
                agent_name="agent-y",
                session_id="mcp-http:2:agent-y",
                session_kind="mcp-http",
                duration_seconds=600,
                reason="r",
            )
        return capture.return_value

    capture.side_effect = claim_sharer
    result = run(*ARGS, "--override-claim")
    assert result.exit_code == 1, result.output
    assert cycle.call_count == 1
    assert "'pi-d' is now claimed by 'agent-y'" in result.output


def test_claim_taken_after_the_override_check_still_stops(lab, hardware):
    """Only the claims the --override-claim check overrode (announced and
    logged) are exempt: one taken right after it, before the test starts,
    stops the test before its first run."""
    import labctl.cli as cli

    run, manager = lab
    cycle, _ = hardware
    _claim(manager, "mcp-http:1:agent-x", "agent-x")
    sharer = manager.create_sbc(name="pi-d", project="test")
    manager.assign_power_plug(sharer.id, PlugType.TASMOTA, "10.0.0.6", 1)
    real = cli._reboot_cycle_delay

    def claim_then_delay(mgr, sbc):
        manager.claim_sbc(
            sbc_name="pi-d",
            agent_name="agent-y",
            session_id="mcp-http:2:agent-y",
            session_kind="mcp-http",
            duration_seconds=600,
            reason="r",
        )
        return real(mgr, sbc)

    with patch.object(cli, "_reboot_cycle_delay", claim_then_delay):
        result = run(*ARGS, "--override-claim")
    assert result.exit_code == 1, result.output
    assert "Overriding 'agent-x's claim on 'pi-c'." in result.output
    cycle.assert_not_called()
    assert "'pi-d' is now claimed by 'agent-y'" in result.output
    assert "Result: STOPPED before the first run" in result.output


def test_stop_on_failure(lab, hardware):
    """#128: the failed run ends the test, exit 1, no further power cycle."""
    from labctl.serial.capture import CaptureResult

    run, _ = lab
    cycle, capture = hardware
    ok = capture.return_value
    capture.side_effect = [ok, CaptureResult(output="panic", lines=1), ok]
    result = run(*ARGS, "--stop-on-failure")
    assert result.exit_code == 1, result.output
    assert cycle.call_count == 2
    assert "stopped_early: true" in result.output
    assert "2 of 3 runs attempted" in result.output


def test_stop_on_failure_exits_1_when_the_last_run_fails(lab, hardware):
    from labctl.serial.capture import CaptureResult

    run, _ = lab
    cycle, capture = hardware
    ok = capture.return_value
    capture.side_effect = [ok, ok, CaptureResult(output="panic", lines=1)]
    result = run(*ARGS, "--stop-on-failure")
    assert result.exit_code == 1, result.output
    assert cycle.call_count == 3
    assert "stopped_early: false" in result.output


def test_stop_on_failure_exits_0_when_all_pass(lab, hardware):
    run, _ = lab
    assert run(*ARGS, "--stop-on-failure").exit_code == 0
