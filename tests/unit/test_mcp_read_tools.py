"""Tools for clients that can't read MCP resources (#103, D039)."""

import json
from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest

pytest.importorskip("mcp")

import anyio  # noqa: E402

import labctl.mcp_server as server  # noqa: E402
from labctl.core import audit, timeutil  # noqa: E402
from labctl.core.database import get_database  # noqa: E402
from labctl.core.manager import ResourceManager  # noqa: E402
from labctl.core.models import (  # noqa: E402
    AddressType,
    PlugType,
    PortType,
)
from labctl.serial.capture import resolve_port  # noqa: E402

# Every resource, and the tool that returns its data. A new resource fails
# test_every_resource_has_a_tool until it is added here with one.
RESOURCE_TOOLS = {
    "lab://sbcs": "sbc_list",
    "lab://sbcs/{sbc_name}": "sbc_info",
    "lab://power/{sbc_name}": "power_state",
    "lab://serial-devices": "serial_device_list",
    "lab://ports": "sbc_list",  # each board's serial_ports
    "lab://health/{sbc_name}": "run_health_check",
    "lab://status": "lab_status",
    "lab://sdwire-devices": "sdwire_list",
    "lab://claims": "list_claims",
    "lab://claims/{sbc_name}": "get_claim",
    "lab://claims/history/{sbc_name}": "claim_history",
    "lab://claims/metrics": "claim_metrics",
    "lab://activity/recent": "activity_list",
    "lab://activity/{sbc_name}": "activity_list",
}

NEW_TOOLS = {
    "sbc_list": {},
    "sbc_info": {"sbc_name": "pi"},
    "power_state": {"sbc_name": "pi"},
    "lab_status": {},
    "serial_device_list": {},
    "sdwire_list": {},
    "claim_history": {"sbc_name": "pi"},
    "claim_metrics": {},
    "activity_list": {"sbc_name": "pi"},
}


@pytest.fixture
def manager(tmp_path):
    m = ResourceManager(get_database(tmp_path / "test.db"))
    pi = m.create_sbc(name="pi", project="P")
    m.create_sbc(name="bare")
    dev = m.create_serial_device(name="port-1", usb_path="1-10.1")
    m.assign_serial_port(
        pi.id,
        PortType.CONSOLE,
        "/dev/lab/port-1",
        alias="pi-con",
        tcp_port=4000,
        serial_device_id=dev.id,
    )
    m.assign_serial_port(pi.id, PortType.DEBUG, "/dev/lab/port-2", tcp_port=4001)
    m.set_network_address(
        pi.id, AddressType.ETHERNET, "10.0.0.5", "aa:bb:cc:dd:ee:ff", "pi.local"
    )
    m.set_network_address(pi.id, AddressType.WIFI, "10.0.1.5")
    m.assign_power_plug(pi.id, PlugType.KASA, "10.0.0.9", 3)
    sd = m.create_sdwire_device(name="sd-1", serial_number="s1")
    m.create_sdwire_device(name="sd-spare", serial_number="s2")
    m.assign_sdwire(pi.id, sd.id)
    with (
        patch("labctl.mcp_server._get_manager", return_value=m),
        patch("labctl.mcp_server._SESSION_ID", "mcp-stdio:5-5"),
        patch("labctl.mcp_server._SESSION_KIND", "mcp-stdio"),
    ):
        yield m


@pytest.fixture
def plug():
    from labctl.power.base import PowerState

    controller = MagicMock()
    controller.get_state.return_value = PowerState.ON
    with patch("labctl.power.base.PowerController.from_plug", return_value=controller):
        yield controller


def _call(name, **args):
    """The tool's own output, through the SDK."""

    async def run():
        return await server.mcp.call_tool(name, args)

    result = anyio.run(run)
    assert not result.is_error, result
    return json.loads(result.content[0].text)


def _resource(uri):
    contents = list(anyio.run(server.mcp.read_resource, uri))
    return json.loads(contents[0].content)


def _claim(manager, session_id, **kw):
    return manager.claim_sbc(
        "pi",
        agent_name="bot",
        session_id=session_id,
        session_kind="mcp-stdio",
        duration_seconds=1800,
        reason="work",
        **kw,
    )


def test_every_resource_has_a_tool():
    resources = {str(r.uri) for r in anyio.run(server.mcp.list_resources)}
    resources |= {r.uri_template for r in anyio.run(server.mcp.list_resource_templates)}
    assert resources == set(RESOURCE_TOOLS)
    tools = {t.name for t in anyio.run(server.mcp.list_tools)}
    assert set(RESOURCE_TOOLS.values()) <= tools


@pytest.mark.parametrize("name", NEW_TOOLS)
def test_annotated_read_only(name):
    tool = {t.name: t for t in anyio.run(server.mcp.list_tools)}[name]
    assert tool.annotations.read_only_hint is True
    assert tool.annotations.destructive_hint is False
    assert tool.annotations.idempotent_hint is True


@pytest.mark.parametrize(
    "uri",
    [
        "lab://sbcs",
        "lab://power/pi",
        "lab://serial-devices",
        "lab://status",
        "lab://sdwire-devices",
        "lab://claims/history/pi",
        "lab://claims/metrics",
        "lab://activity/recent",
        "lab://activity/pi",
    ],
)
def test_tool_returns_the_resources_data(manager, plug, uri):
    _claim(manager, "mcp-stdio:1-1")
    manager.release_claim("pi", "mcp-stdio:1-1")
    template = uri.replace("/pi", "/{sbc_name}")
    args = {"sbc_name": "pi"} if template != uri else {}
    data = _call(RESOURCE_TOOLS[template], **args)
    assert data
    assert data == _resource(uri)


def test_sbc_list_covers_the_ports_resource(manager):
    def by_device(ports):
        return sorted(ports, key=lambda p: p["device"])

    listed = [
        {"sbc": s["name"], **p}
        for s in _call("sbc_list")
        for p in s.get("serial_ports", [])
    ]
    assert len(listed) == 2
    assert by_device(listed) == by_device(_resource("lab://ports"))


def _contains(whole, part):
    if isinstance(part, dict):
        return all(k in whole and _contains(whole[k], v) for k, v in part.items())
    if isinstance(part, list):
        return len(whole) == len(part) and all(map(_contains, whole, part))
    return whole == part


@pytest.mark.parametrize("name", ["pi", "bare"])
def test_sbc_info_has_all_the_resource_has(manager, name):
    assert _contains(_call("sbc_info", sbc_name=name), _resource(f"lab://sbcs/{name}"))


class TestSbcInfo:
    def test_everything_registered(self, manager):
        info = _call("sbc_info", sbc_name="pi")
        assert info["primary_ip"] == "10.0.0.5"
        eth, wifi = info["network_addresses"]
        assert (eth["type"], eth["ip"], eth["mac"], eth["hostname"]) == (
            "ethernet",
            "10.0.0.5",
            "aa:bb:cc:dd:ee:ff",
            "pi.local",
        )
        assert eth["source"] == wifi["source"] == "registered"
        assert (wifi["type"], wifi["ip"], wifi["mac"]) == ("wifi", "10.0.1.5", None)
        assert info["power_plug"] == {"type": "kasa", "address": "10.0.0.9", "index": 3}
        assert info["sdwire"]["name"] == "sd-1"
        assert info["bindings"] == []
        assert info["claimed"] is False and info["claim"] is None

    def test_empty_board_says_so(self, manager):
        info = _call("sbc_info", sbc_name="bare")
        assert info["primary_ip"] is None
        assert info["serial_ports"] == info["network_addresses"] == []
        assert info["power_plug"] is None and info["sdwire"] is None
        assert info["bindings"] == []

    def test_bindings(self, manager):
        from labctl.core.models import ChannelState, DriverName, ShapeMode

        relay = manager.create_actuator(
            name="relay", driver=DriverName.LCUS1_SERIAL, device_path="/dev/null"
        )
        manager.add_actuator_channel(relay.id, 1)
        channel = manager.list_actuator_channels(relay.id)[0]
        manager.create_binding(
            sbc_id=manager.get_sbc_by_name("pi").id,
            purpose="recovery_mode",
            actuator_channel_id=channel.id,
            shape_mode=ShapeMode.LATCH,
            shape_active=ChannelState.CLOSED,
        )
        info = _call("sbc_info", sbc_name="pi")
        assert info["bindings"] == _call("bindings_list", sbc_name="pi")
        assert info["bindings"][0]["actuator_name"] == "relay"

    def test_unknown_board(self, manager):
        for tool in ("sbc_info", "claim_history", "activity_list"):
            assert _call(tool, sbc_name="nope")["error"] == "unknown_sbc"

    def test_port_name_is_what_serial_tools_take(self, manager):
        console, debug = _call("sbc_info", sbc_name="pi")["serial_ports"]
        assert console["port_name"] == "pi-con"
        assert resolve_port(manager, "pi-con").device_path == console["device"]
        # No alias and not the console: no name reaches it.
        assert debug["port_name"] is None

    def test_console_without_alias_goes_by_the_board_name(self, manager):
        bare = manager.get_sbc_by_name("bare")
        manager.assign_serial_port(bare.id, PortType.CONSOLE, "/dev/lab/port-3")
        (port,) = _call("sbc_info", sbc_name="bare")["serial_ports"]
        assert port["port_name"] == "bare"
        # Another port takes that name as its alias: it no longer does.
        pi = manager.get_sbc_by_name("pi")
        manager.assign_serial_port(
            pi.id, PortType.JTAG, "/dev/lab/port-4", alias="bare"
        )
        (port,) = _call("sbc_info", sbc_name="bare")["serial_ports"]
        assert port["port_name"] is None

    def test_address_dates(self, manager):
        old = timeutil.now() - timedelta(days=20)
        manager.db.execute_modify(
            "UPDATE network_addresses SET created_at = ?", (timeutil.to_db_s(old),)
        )
        manager.db.execute_modify(
            "UPDATE audit_log SET logged_at = ?", (timeutil.to_db_ms(old),)
        )
        pi = manager.get_sbc_by_name("pi")
        before = timeutil.now() - timedelta(seconds=1)
        manager.set_network_address(pi.id, AddressType.ETHERNET, "10.0.0.6")
        eth, wifi = _call("sbc_info", sbc_name="pi")["network_addresses"]
        assert eth["ip"] == "10.0.0.6"
        # Setting it again keeps the first date and moves the last.
        assert timeutil.from_db(eth["registered_at"]) < before - timedelta(days=19)
        assert timeutil.from_db(eth["last_set_at"]) >= before
        assert timeutil.from_db(wifi["last_set_at"]) < before - timedelta(days=19)

    def test_last_set_unknown_once_the_event_is_pruned(self, manager):
        manager.db.execute_modify("DELETE FROM audit_log")
        eth = _call("sbc_info", sbc_name="pi")["network_addresses"][0]
        assert eth["last_set_at"] is None
        assert eth["registered_at"]


class TestClaimsAndCustody:
    def test_someone_elses_claim_is_shown_and_not_refused(self, manager, plug):
        _claim(manager, "mcp-stdio:1-1")
        info = _call("sbc_info", sbc_name="pi")
        assert info["claimed"] is True
        assert info["claim"]["agent_name"] == "bot"
        assert info["claim"]["session_kind"] == "mcp-stdio"
        for name, args in NEW_TOOLS.items():
            assert "sbc_claimed" not in json.dumps(_call(name, **args))

    def test_reads_claim_nothing_and_record_nothing(self, manager, plug):
        before = audit.query_events(manager.db, limit=1000)
        for name, args in NEW_TOOLS.items():
            _call(name, **args)
        assert audit.query_events(manager.db, limit=1000) == before
        assert manager.list_active_claims() == []

    def test_database_reads_do_not_extend_your_fixed_claim(self, manager, plug):
        """As get_claim: looking a board up isn't work on it."""
        _claim(manager, "mcp-stdio:5-5")
        old = timeutil.to_db_s(timeutil.now() - timedelta(minutes=10))
        manager.db.execute_modify("UPDATE claims SET last_activity = ?", (old,))

        def activity():
            row = manager.db.execute_one("SELECT last_activity FROM claims")
            return row["last_activity"]

        assert manager.get_active_claim("pi").session_id == "mcp-stdio:5-5"
        for name in set(NEW_TOOLS) & server._UNLOCKED_READ_TOOLS:
            _call(name, **NEW_TOOLS[name])
        assert activity() == old
        _call("power_state", sbc_name="pi")  # as power_read
        assert activity() != old


class TestHardwareLock:
    def test_database_reads_do_not_wait_for_it(self, manager):
        with server._HARDWARE_LOCK:  # another board's flash_image
            for name in set(NEW_TOOLS) & server._UNLOCKED_READ_TOOLS:
                getattr(server, name)(**NEW_TOOLS[name])

    @pytest.mark.parametrize("name", ["power_state", "lab_status"])
    def test_plug_reads_hold_it(self, manager, plug, name):
        from labctl.power.base import PowerState

        def get_state():
            assert server._HARDWARE_LOCK.locked()
            return PowerState.ON

        plug.get_state.side_effect = get_state
        assert '"on"' in json.dumps(_call(name, **NEW_TOOLS[name]))
        assert not server._HARDWARE_LOCK.locked()


def test_power_state_without_plug_or_board(manager):
    assert "No power plug" in _call("power_state", sbc_name="bare")["error"]
    assert "not found" in _call("power_state", sbc_name="nope")["error"]


def test_removed_boards_activity_stays_readable(manager):
    manager.delete_sbc(manager.get_sbc_by_name("bare").id)
    assert isinstance(_call("activity_list", sbc_name="bare"), list)


def test_health_check_gives_all_the_resource_gives(manager):
    from labctl.health.checks import CheckResult, CheckType, HealthCheckSummary
    from labctl.power.base import PowerState

    def result(check, success, message):
        return CheckResult("pi", check, success, message, duration_ms=1.0)

    summary = HealthCheckSummary(
        sbc_name="pi",
        ping_result=result(CheckType.PING, False, "no reply"),
        serial_result=result(CheckType.SERIAL, True, "port open"),
        power_result=result(CheckType.POWER, False, "plug timed out"),
        power_state=PowerState.UNKNOWN,
    )
    summary.recommended_status = summary.determine_status()
    with patch("labctl.health.checks.HealthChecker.check_sbc", return_value=summary):
        (entry,) = _call("run_health_check", sbc_name="pi")
        resource = _resource("lab://health/pi")
    messages = entry["messages"]
    assert resource == {
        "sbc": entry["sbc"],
        "ping": {"success": entry["ping"], "message": messages["ping"]},
        "serial": {"success": entry["serial"], "message": messages["serial"]},
        "power": {
            "state": entry["power"],
            "success": entry["power_success"],
            "message": messages["power"],
        },
        "recommended_status": entry["status"],
    }
    assert entry["power_success"] is False


def test_prompts_name_tools_not_resources(manager):
    assert "lab://" not in server.debug_sbc("pi") + server.lab_report()
    assert "sbc_info" in server.debug_sbc("pi")
