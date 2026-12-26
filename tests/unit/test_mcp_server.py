"""Unit tests for MCP server tools and resources."""

import json
import os
from datetime import datetime, timedelta, timezone
from unittest.mock import ANY, MagicMock, patch

import pytest

from labctl.core import audit
from labctl.core.database import get_database
from labctl.core.manager import ResourceManager
from labctl.core.models import AddressType, PlugType, PortType


@pytest.fixture
def manager(tmp_path):
    """Create a test manager with temporary database."""
    db = get_database(tmp_path / "test.db")
    return ResourceManager(db)


@pytest.fixture
def populated_manager(manager):
    """Manager with SBCs, ports, network, and power plug data."""
    sbc1 = manager.create_sbc(
        name="test-sbc-1", project="ProjectA", description="First test SBC"
    )
    manager.create_sbc(name="test-sbc-2", project="ProjectB", ssh_user="admin")

    device = manager.create_serial_device(
        name="port-1", usb_path="1-10.1.3", vendor="FTDI", model="FT232R"
    )

    manager.assign_serial_port(
        sbc_id=sbc1.id,
        port_type=PortType.CONSOLE,
        device_path="/dev/lab/port-1",
        tcp_port=4000,
        alias="sbc1-console",
        serial_device_id=device.id,
    )

    manager.set_network_address(
        sbc_id=sbc1.id,
        address_type=AddressType.ETHERNET,
        ip_address="192.168.1.100",
    )

    manager.assign_power_plug(
        sbc_id=sbc1.id,
        plug_type=PlugType.TASMOTA,
        address="192.168.1.200",
    )

    sdwire = manager.create_sdwire_device(
        name="sdwire-1",
        serial_number="bdgrd_sdwirec_001",
    )
    manager.assign_sdwire(sbc1.id, sdwire.id)

    return manager


@pytest.fixture(autouse=True)
def _skip_destructive_confirmation(request):
    """Most tests exercise a tool's own behaviour, so skip the two-step
    confirmation (D012) unless a test is marked ``confirmation``; those
    test the confirmation flow itself."""
    if request.node.get_closest_marker("confirmation"):
        yield
        return
    with patch("labctl.mcp_server._confirmation_required", return_value=False):
        yield


@pytest.fixture
def allow_tmp_host_paths(request, tmp_path):
    """Allow MCP host file access under a per-test directory (D012).

    The tools open host files at check time, so the files the tests name
    must exist: they're created here, and test classes use
    ``self.host_dir`` to build paths.
    """
    from labctl.core.config import Config

    for name in ("local.bin", "a.bin", "test.img", "test.bin"):
        (tmp_path / name).write_bytes(b"\0")
    if request.instance is not None:
        request.instance.host_dir = tmp_path
    config = Config()
    config.mcp.allowed_read_paths = [str(tmp_path)]
    config.mcp.allowed_write_paths = [str(tmp_path)]
    with patch("labctl.mcp_server._get_config", return_value=config):
        yield config


@pytest.fixture
def board_off():
    """Power plug reports OFF, so the read-only SD tools may switch the mux."""
    from labctl.power.base import PowerState

    power = MagicMock()
    power.get_state.return_value = PowerState.OFF
    with patch("labctl.power.base.PowerController.from_plug", return_value=power):
        yield power


@pytest.fixture
def mock_manager(populated_manager, tmp_path):
    """Patch _get_manager in mcp_server to use the test manager."""
    with patch("labctl.mcp_server._get_manager", return_value=populated_manager):
        yield populated_manager


# ---------------------------------------------------------------------------
# Resource tests
# ---------------------------------------------------------------------------


class TestMcpResources:
    """Tests for MCP resource handlers."""

    def test_list_sbcs(self, mock_manager):
        from labctl.mcp_server import list_sbcs

        result = json.loads(list_sbcs())
        assert len(result) == 2
        names = {s["name"] for s in result}
        assert names == {"test-sbc-1", "test-sbc-2"}

    def test_list_sbcs_includes_details(self, mock_manager):
        from labctl.mcp_server import list_sbcs

        result = json.loads(list_sbcs())
        sbc1 = next(s for s in result if s["name"] == "test-sbc-1")
        assert sbc1["project"] == "ProjectA"
        assert sbc1["primary_ip"] == "192.168.1.100"
        assert sbc1["power_plug"]["type"] == "tasmota"
        assert sbc1["power_plug"]["address"] == "192.168.1.200"
        assert len(sbc1["serial_ports"]) == 1
        assert sbc1["serial_ports"][0]["alias"] == "sbc1-console"
        assert sbc1["serial_ports"][0]["serial_device"] == "port-1"

    def test_get_sbc_details(self, mock_manager):
        from labctl.mcp_server import get_sbc_details

        result = json.loads(get_sbc_details("test-sbc-1"))
        assert result["name"] == "test-sbc-1"
        assert result["description"] == "First test SBC"
        assert result["ssh_user"] == "root"
        assert len(result["serial_ports"]) == 1
        assert len(result["network_addresses"]) == 1

    def test_get_sbc_details_not_found(self, mock_manager):
        from labctl.mcp_server import get_sbc_details

        result = json.loads(get_sbc_details("nonexistent"))
        assert "error" in result

    def test_list_serial_devices(self, mock_manager):
        from labctl.mcp_server import list_serial_devices

        result = json.loads(list_serial_devices())
        assert len(result) == 1
        assert result[0]["name"] == "port-1"
        assert result[0]["usb_path"] == "1-10.1.3"
        assert result[0]["vendor"] == "FTDI"
        assert result[0]["model"] == "FT232R"

    def test_list_ports(self, mock_manager):
        from labctl.mcp_server import list_ports

        result = json.loads(list_ports())
        assert len(result) == 1
        assert result[0]["sbc"] == "test-sbc-1"
        assert result[0]["alias"] == "sbc1-console"
        assert result[0]["device"] == "/dev/lab/port-1"
        assert result[0]["tcp_port"] == 4000
        assert result[0]["serial_device"] == "port-1"

    def test_get_sbc_details_no_power_plug(self, mock_manager):
        from labctl.mcp_server import get_sbc_details

        result = json.loads(get_sbc_details("test-sbc-2"))
        assert result["name"] == "test-sbc-2"
        assert result["ssh_user"] == "admin"
        assert "power_plug" not in result


# ---------------------------------------------------------------------------
# Tool tests
# ---------------------------------------------------------------------------


class TestMcpTools:
    """Tests for MCP tool handlers."""

    def test_add_sbc_records_mcp_actor_and_source(self, mock_manager):
        from labctl.mcp_server import add_sbc

        with patch("labctl.mcp_server._get_session_id", return_value="mcp-stdio:test"):
            result = add_sbc(name="mcp-audit-sbc")

        data = json.loads(result)
        assert data["created"]["name"] == "mcp-audit-sbc"

        row = mock_manager.db.execute_one(
            "SELECT actor, source FROM audit_log "
            "WHERE action = 'create' AND entity_name = ?",
            ("mcp-audit-sbc",),
        )
        assert row["actor"] == "mcp-stdio:test"
        assert row["source"] == "mcp"

    def test_add_sbc(self, mock_manager):
        from labctl.mcp_server import add_sbc

        result = add_sbc(name="new-sbc", project="TestProj", description="A new board")
        data = json.loads(result)
        assert data["created"]["name"] == "new-sbc"
        assert data["created"]["project"] == "TestProj"

    def test_add_sbc_duplicate(self, mock_manager):
        from labctl.mcp_server import add_sbc

        result = add_sbc(name="test-sbc-1")
        assert "Error" in result

    def test_remove_sbc(self, mock_manager):
        from labctl.mcp_server import remove_sbc

        result = remove_sbc(name="test-sbc-2")
        assert "Removed" in result

    def test_remove_sbc_not_found(self, mock_manager):
        from labctl.mcp_server import remove_sbc

        result = remove_sbc(name="nope")
        assert "not found" in result

    def test_update_sbc(self, mock_manager):
        from labctl.mcp_server import update_sbc

        result = update_sbc(name="test-sbc-1", project="NewProject")
        data = json.loads(result)
        assert data["updated"]["project"] == "NewProject"

    def test_update_sbc_rename(self, mock_manager):
        from labctl.mcp_server import update_sbc

        result = update_sbc(name="test-sbc-2", rename="renamed-sbc")
        data = json.loads(result)
        assert data["updated"]["name"] == "renamed-sbc"

    def test_update_sbc_not_found(self, mock_manager):
        from labctl.mcp_server import update_sbc

        result = update_sbc(name="nope", project="X")
        assert "not found" in result

    def test_assign_serial_port(self, mock_manager):
        from labctl.mcp_server import assign_serial_port

        result = assign_serial_port(
            sbc_name="test-sbc-2",
            port_type="console",
            device="/dev/lab/new-port",
            alias="sbc2-console",
        )
        assert "Assigned" in result
        assert "sbc2-console" not in result or "tcp:" in result

    def test_assign_serial_port_uses_base_tcp_port(self, mock_manager):
        """serial.base_tcp_port sets where auto-assignment starts."""
        from labctl.mcp_server import assign_serial_port

        mock_manager.base_tcp_port = 6500
        result = assign_serial_port(
            sbc_name="test-sbc-2", port_type="console", device="/dev/lab/b"
        )
        assert "(tcp:6500)" in result

    def test_manager_built_with_base_tcp_port(self, tmp_path):
        """The server's manager takes serial.base_tcp_port from the config."""
        from labctl import mcp_server
        from labctl.core.config import Config

        config = Config.from_dict(
            {
                "database_path": str(tmp_path / "t.db"),
                "serial": {"base_tcp_port": 6500},
            }
        )
        with patch("labctl.core.config.load_config", return_value=config):
            assert mcp_server._get_manager().base_tcp_port == 6500

    def test_assign_serial_port_bad_sbc(self, mock_manager):
        from labctl.mcp_server import assign_serial_port

        result = assign_serial_port(
            sbc_name="nope", port_type="console", device="/dev/lab/x"
        )
        assert "not found" in result

    def test_assign_power_plug(self, mock_manager):
        from labctl.mcp_server import assign_power_plug

        result = assign_power_plug(
            sbc_name="test-sbc-2",
            plug_type="shelly",
            address="192.168.1.50",
        )
        assert "Assigned" in result
        assert "shelly" in result

    def test_set_network_address(self, mock_manager):
        from labctl.mcp_server import set_network_address

        result = set_network_address(
            sbc_name="test-sbc-2",
            address_type="ethernet",
            ip_address="10.0.0.50",
        )
        assert "Set" in result
        assert "10.0.0.50" in result

    def test_set_network_address_bad_sbc(self, mock_manager):
        from labctl.mcp_server import set_network_address

        result = set_network_address(
            sbc_name="nope", address_type="ethernet", ip_address="1.1.1.1"
        )
        assert "not found" in result


class TestMcpPowerTools:
    """Tests for power control tools (using mock controller)."""

    def test_power_on_no_plug(self, mock_manager):
        from labctl.mcp_server import power_on

        result = power_on(sbc_name="test-sbc-2")
        assert "No power plug" in result

    def test_power_off_no_plug(self, mock_manager):
        from labctl.mcp_server import power_off

        result = power_off(sbc_name="test-sbc-2")
        assert "No power plug" in result

    def test_power_cycle_no_plug(self, mock_manager):
        from labctl.mcp_server import power_cycle

        result = power_cycle(sbc_name="test-sbc-2")
        assert "No power plug" in result

    def test_power_on_not_found(self, mock_manager):
        from labctl.mcp_server import power_on

        result = power_on(sbc_name="nope")
        assert "not found" in result

    def test_power_on_with_plug(self, mock_manager):
        """Test power_on with a real plug assignment (mocked controller)."""
        from unittest.mock import MagicMock

        from labctl.mcp_server import power_on

        mock_ctrl = MagicMock()
        mock_ctrl.power_on.return_value = True

        with patch("labctl.power.base.PowerController.from_plug") as mock_from_plug:
            mock_from_plug.return_value = mock_ctrl
            result = power_on(sbc_name="test-sbc-1")

        assert "Power ON" in result
        mock_ctrl.power_on.assert_called_once()

    def test_power_off_with_plug(self, mock_manager):
        from unittest.mock import MagicMock

        from labctl.mcp_server import power_off

        mock_ctrl = MagicMock()
        mock_ctrl.power_off.return_value = True

        with patch("labctl.power.base.PowerController.from_plug") as mock_from_plug:
            mock_from_plug.return_value = mock_ctrl
            result = power_off(sbc_name="test-sbc-1")

        assert "Power OFF" in result

    def test_power_cycle_with_plug(self, mock_manager):
        from unittest.mock import MagicMock

        from labctl.mcp_server import power_cycle

        mock_ctrl = MagicMock()
        mock_ctrl.power_off.return_value = True
        mock_ctrl.power_on.return_value = True

        with (
            patch("labctl.power.base.PowerController.from_plug") as mock_from_plug,
            patch("labctl.actuators.runtime.time.sleep") as sleep,
        ):
            mock_from_plug.return_value = mock_ctrl
            result = power_cycle(sbc_name="test-sbc-1", delay=5.0)

        assert "Power cycled" in result
        # Off, wait, on (with pre_power bindings applied in between).
        mock_ctrl.power_off.assert_called_once()
        sleep.assert_called_once_with(5.0)
        mock_ctrl.power_on.assert_called_once()

    def test_power_on_failure(self, mock_manager):
        from unittest.mock import MagicMock

        from labctl.mcp_server import power_on

        mock_ctrl = MagicMock()
        mock_ctrl.power_on.return_value = False

        with patch("labctl.power.base.PowerController.from_plug") as mock_from_plug:
            mock_from_plug.return_value = mock_ctrl
            result = power_on(sbc_name="test-sbc-1")

        assert "Failed" in result

    def test_power_on_runtime_error(self, mock_manager):
        from unittest.mock import MagicMock

        from labctl.mcp_server import power_on

        mock_ctrl = MagicMock()
        mock_ctrl.power_on.side_effect = RuntimeError("device unreachable")

        with patch("labctl.power.base.PowerController.from_plug") as mock_from_plug:
            mock_from_plug.return_value = mock_ctrl
            result = power_on(sbc_name="test-sbc-1")

        assert "Error" in result
        assert "device unreachable" in result


class TestMcpSDWireResource:
    """Tests for SDWire MCP resource."""

    def test_list_sdwire_devices(self, mock_manager):
        from labctl.mcp_server import list_sdwire_devices

        result = json.loads(list_sdwire_devices())
        assert len(result) == 1
        assert result[0]["name"] == "sdwire-1"
        assert result[0]["serial_number"] == "bdgrd_sdwirec_001"
        assert result[0]["assigned_to"] == "test-sbc-1"

    def test_sbc_details_includes_sdwire(self, mock_manager):
        from labctl.mcp_server import get_sbc_details

        result = json.loads(get_sbc_details("test-sbc-1"))
        assert "sdwire" in result
        assert result["sdwire"]["name"] == "sdwire-1"
        assert result["sdwire"]["serial_number"] == "bdgrd_sdwirec_001"

    def test_sbc_without_sdwire(self, mock_manager):
        from labctl.mcp_server import get_sbc_details

        result = json.loads(get_sbc_details("test-sbc-2"))
        assert "sdwire" not in result

    def test_list_sbcs_includes_sdwire(self, mock_manager):
        from labctl.mcp_server import list_sbcs

        result = json.loads(list_sbcs())
        sbc1 = next(s for s in result if s["name"] == "test-sbc-1")
        assert "sdwire" in sbc1
        assert sbc1["sdwire"]["name"] == "sdwire-1"


@pytest.mark.usefixtures("allow_tmp_host_paths")
@pytest.mark.usefixtures("no_sleep")
class TestMcpSDWireTools:
    """Tests for SDWire MCP tools."""

    def test_sdwire_to_dut_no_sdwire(self, mock_manager):
        from labctl.mcp_server import sdwire_to_dut

        result = sdwire_to_dut(sbc_name="test-sbc-2")
        assert "No SDWire" in result

    def test_sdwire_to_host_no_sdwire(self, mock_manager):
        from labctl.mcp_server import sdwire_to_host

        result = sdwire_to_host(sbc_name="test-sbc-2")
        assert "No SDWire" in result

    def test_sdwire_to_dut_not_found(self, mock_manager):
        from labctl.mcp_server import sdwire_to_dut

        result = sdwire_to_dut(sbc_name="nope")
        assert "not found" in result

    def test_sdwire_to_host_not_found(self, mock_manager):
        from labctl.mcp_server import sdwire_to_host

        result = sdwire_to_host(sbc_name="nope")
        assert "not found" in result

    def test_sdwire_to_dut_with_device(self, mock_manager):
        from unittest.mock import MagicMock

        from labctl.mcp_server import sdwire_to_dut

        mock_ctrl_instance = MagicMock()

        with patch("labctl.sdwire.SDWireController", return_value=mock_ctrl_instance):
            result = sdwire_to_dut(sbc_name="test-sbc-1")

        assert "switched to DUT" in result
        mock_ctrl_instance.switch_to_dut.assert_called_once()

    def test_sdwire_to_host_with_device(self, mock_manager, board_off):
        """Waits for the card to be readable and reports its device.

        board_off: test-sbc-1 has a (fixture) Tasmota plug; without the mock
        the power guard made a real HTTP call and waited out a 5 s timeout.
        """
        from unittest.mock import MagicMock

        from labctl.mcp_server import sdwire_to_host

        mock_ctrl_instance = MagicMock()
        mock_ctrl_instance.wait_for_host.return_value = "/dev/sdb"

        with patch("labctl.sdwire.SDWireController", return_value=mock_ctrl_instance):
            result = sdwire_to_host(sbc_name="test-sbc-1")

        assert "switched to host" in result
        assert "/dev/sdb" in result
        mock_ctrl_instance.switch_to_host.assert_called_once()
        mock_ctrl_instance.wait_for_host.assert_called_once()

    def test_sdwire_to_host_warns_when_card_not_readable(self, mock_manager, board_off):
        from labctl.mcp_server import sdwire_to_host

        mock_ctrl = MagicMock()
        mock_ctrl.wait_for_host.return_value = None

        with patch("labctl.sdwire.SDWireController", return_value=mock_ctrl):
            result = sdwire_to_host(sbc_name="test-sbc-1")

        assert "switched to host" in result
        assert "not readable on the host within 10s" in result

    def test_sdwire_to_host_uses_mutating_claim_check(self, mock_manager):
        from labctl.mcp_server import sdwire_to_host

        claim_check = MagicMock(return_value=None)
        mock_ctrl = MagicMock()

        with patch("labctl.mcp_server._check_claim", claim_check):
            with patch("labctl.sdwire.SDWireController", return_value=mock_ctrl):
                sdwire_to_host(sbc_name="test-sbc-1", force=True)

        claim_check.assert_called_once_with(mock_manager, "test-sbc-1", mutating=True)

    def test_sdwire_to_host_rejects_powered_on(self, mock_manager):
        """Test that sdwire_to_host rejects when SBC is powered on."""
        from labctl.mcp_server import sdwire_to_host
        from labctl.power.base import PowerState

        mock_power = MagicMock()
        mock_power.get_state.return_value = PowerState.ON

        with patch(
            "labctl.power.base.PowerController.from_plug", return_value=mock_power
        ):
            result = sdwire_to_host(sbc_name="test-sbc-1")

        assert "Error" in result
        assert "powered on" in result

    def test_sdwire_to_host_force_overrides(self, mock_manager):
        """Test that force=True bypasses power check."""
        from labctl.mcp_server import sdwire_to_host
        from labctl.power.base import PowerState

        mock_power = MagicMock()
        mock_power.get_state.return_value = PowerState.ON

        mock_ctrl = MagicMock()
        mock_ctrl.get_block_device.return_value = "/dev/sdb"

        with patch(
            "labctl.power.base.PowerController.from_plug", return_value=mock_power
        ):
            with patch("labctl.sdwire.SDWireController", return_value=mock_ctrl):
                result = sdwire_to_host(sbc_name="test-sbc-1", force=True)

        assert "switched to host" in result

    def test_sdwire_to_host_allows_powered_off(self, mock_manager):
        """Test that sdwire_to_host allows when SBC is powered off."""
        from labctl.mcp_server import sdwire_to_host
        from labctl.power.base import PowerState

        mock_power = MagicMock()
        mock_power.get_state.return_value = PowerState.OFF

        mock_ctrl = MagicMock()
        mock_ctrl.get_block_device.return_value = "/dev/sdb"

        with patch(
            "labctl.power.base.PowerController.from_plug", return_value=mock_power
        ):
            with patch("labctl.sdwire.SDWireController", return_value=mock_ctrl):
                result = sdwire_to_host(sbc_name="test-sbc-1")

        assert "switched to host" in result

    def _drop_plug(self, manager):
        sbc = manager.get_sbc_by_name("test-sbc-1")
        manager.db.execute_modify("DELETE FROM power_plugs WHERE sbc_id = ?", (sbc.id,))

    def test_sdwire_to_host_refuses_no_power_plug(self, mock_manager):
        """Fails closed (#41): with no plug labctl can't confirm it's off."""
        from labctl.mcp_server import sdwire_to_host

        self._drop_plug(mock_manager)
        mock_ctrl = MagicMock()
        with patch("labctl.sdwire.SDWireController", return_value=mock_ctrl):
            result = sdwire_to_host(sbc_name="test-sbc-1")

        assert result.startswith("Error: test-sbc-1 has no power plug")
        assert "force=true" in result
        mock_ctrl.switch_to_host.assert_not_called()

    def test_sdwire_to_host_force_without_power_plug(self, mock_manager):
        from labctl.mcp_server import sdwire_to_host

        self._drop_plug(mock_manager)
        mock_ctrl = MagicMock()
        mock_ctrl.wait_for_host.return_value = "/dev/sdb"
        with patch("labctl.sdwire.SDWireController", return_value=mock_ctrl):
            result = sdwire_to_host(sbc_name="test-sbc-1", force=True)

        assert "switched to host" in result
        mock_ctrl.switch_to_host.assert_called_once()

    def test_sdwire_to_host_refuses_unreadable_plug(self, mock_manager):
        from labctl.mcp_server import sdwire_to_host

        mock_power = MagicMock()
        mock_power.get_state.side_effect = RuntimeError("plug unreachable")
        mock_ctrl = MagicMock()
        with (
            patch(
                "labctl.power.base.PowerController.from_plug", return_value=mock_power
            ),
            patch("labctl.sdwire.SDWireController", return_value=mock_ctrl),
        ):
            result = sdwire_to_host(sbc_name="test-sbc-1")

        assert "could not read the power state of test-sbc-1" in result
        assert "plug unreachable" in result
        mock_ctrl.switch_to_host.assert_not_called()

    def test_sdwire_to_host_refuses_unknown_state(self, mock_manager):
        from labctl.mcp_server import sdwire_to_host
        from labctl.power.base import PowerState

        mock_power = MagicMock()
        mock_power.get_state.return_value = PowerState.UNKNOWN
        mock_ctrl = MagicMock()
        with (
            patch(
                "labctl.power.base.PowerController.from_plug", return_value=mock_power
            ),
            patch("labctl.sdwire.SDWireController", return_value=mock_ctrl),
        ):
            result = sdwire_to_host(sbc_name="test-sbc-1")

        assert "power state of test-sbc-1 is unknown" in result
        mock_ctrl.switch_to_host.assert_not_called()

    def test_sdwire_to_dut_runtime_error(self, mock_manager):
        from unittest.mock import MagicMock

        from labctl.mcp_server import sdwire_to_dut

        mock_ctrl_instance = MagicMock()
        mock_ctrl_instance.switch_to_dut.side_effect = RuntimeError("device not found")

        with patch("labctl.sdwire.SDWireController", return_value=mock_ctrl_instance):
            result = sdwire_to_dut(sbc_name="test-sbc-1")

        assert "Error" in result
        assert "device not found" in result

    def test_sdwire_update_no_sdwire(self, mock_manager):
        from labctl.mcp_server import sdwire_update

        result = sdwire_update(
            sbc_name="test-sbc-2", partition=1, copies=[f"{self.host_dir}/a.bin:b.bin"]
        )
        assert "No SDWire" in result

    def test_sdwire_update_not_found(self, mock_manager):
        from labctl.mcp_server import sdwire_update

        result = sdwire_update(
            sbc_name="nope", partition=1, copies=[f"{self.host_dir}/a.bin:b.bin"]
        )
        assert "not found" in result

    def test_sdwire_update_bad_copy_format(self, mock_manager):
        from labctl.mcp_server import sdwire_update

        result = sdwire_update(sbc_name="test-sbc-1", partition=1, copies=["no-colon"])
        assert "Invalid copy format" in result

    def test_sdwire_update_success(self, mock_manager):
        from unittest.mock import MagicMock

        from labctl.mcp_server import sdwire_update

        mock_ctrl_instance = MagicMock()
        mock_ctrl_instance.update_files.return_value = {
            "copied": ["kernel.img"],
            "renamed": [],
            "deleted": [],
        }
        mock_power = MagicMock()

        with patch("labctl.sdwire.SDWireController", return_value=mock_ctrl_instance):
            with patch(
                "labctl.power.base.PowerController.from_plug",
                return_value=mock_power,
            ):
                result = sdwire_update(
                    sbc_name="test-sbc-1",
                    partition=1,
                    copies=[f"{self.host_dir}/local.bin:kernel.img"],
                )

        assert "Copied" in result
        assert "kernel.img" in result
        mock_ctrl_instance.switch_to_host.assert_called_once()
        mock_ctrl_instance.switch_to_dut.assert_called_once()

    def test_sdwire_update_uses_mutating_claim_check(self, mock_manager):
        from labctl.mcp_server import sdwire_update

        claim_check = MagicMock(return_value=None)
        mock_ctrl = MagicMock()
        mock_ctrl.update_files.return_value = {
            "copied": [],
            "renamed": [],
            "deleted": [],
        }
        mock_power = MagicMock()

        with patch("labctl.mcp_server._check_claim", claim_check):
            with patch("labctl.sdwire.SDWireController", return_value=mock_ctrl):
                with patch(
                    "labctl.power.base.PowerController.from_plug",
                    return_value=mock_power,
                ):
                    sdwire_update(
                        sbc_name="test-sbc-1",
                        partition=1,
                        copies=[f"{self.host_dir}/local.bin:kernel.img"],
                    )

        claim_check.assert_called_once_with(mock_manager, "test-sbc-1", mutating=True)

    def test_sdwire_update_with_reboot(self, mock_manager):
        from unittest.mock import MagicMock

        from labctl.mcp_server import sdwire_update

        mock_ctrl_instance = MagicMock()
        mock_ctrl_instance.update_files.return_value = {
            "copied": ["kernel.img"],
            "renamed": [],
            "deleted": [],
        }

        mock_power = MagicMock()
        mock_power.power_off.return_value = True
        mock_power.power_on.return_value = True

        with patch("labctl.sdwire.SDWireController", return_value=mock_ctrl_instance):
            with (
                patch(
                    "labctl.power.base.PowerController.from_plug",
                    return_value=mock_power,
                ),
                patch("labctl.actuators.runtime.time.sleep"),
            ):
                result = sdwire_update(
                    sbc_name="test-sbc-1",
                    partition=1,
                    copies=[f"{self.host_dir}/local.bin:kernel.img"],
                    reboot=True,
                )

        assert "Power cycled" in result
        mock_power.power_on.assert_called_once()

    def test_sdwire_update_reboot_relay_failure_is_reported(self, mock_manager):
        """Files are updated; a strap that can't be applied is said, not raised."""
        from unittest.mock import MagicMock

        from labctl.actuators.runtime import ActuationError
        from labctl.mcp_server import sdwire_update

        mock_ctrl_instance = MagicMock()
        mock_ctrl_instance.update_files.return_value = {
            "copied": ["kernel.img"],
            "renamed": [],
            "deleted": [],
        }
        with (
            patch("labctl.sdwire.SDWireController", return_value=mock_ctrl_instance),
            patch("labctl.power.base.PowerController.from_plug"),
            patch(
                "labctl.actuators.runtime.power_cycle_with_bindings",
                side_effect=ActuationError("relay gone"),
            ) as cycle,
        ):
            result = sdwire_update(
                sbc_name="test-sbc-1",
                partition=1,
                copies=[f"{self.host_dir}/local.bin:kernel.img"],
                reboot=True,
            )

        assert result == (
            "Error: power cycle failed and test-sbc-1 may be off: relay gone. "
            "(Partition 1: Copied: kernel.img, done.)"
        )
        assert cycle.call_args.args[1].name == "test-sbc-1"

    def test_sdwire_update_reboot_relay_checked_up_front(self, mock_manager):
        """A relay the reboot needs is found before power-off and the write."""
        from unittest.mock import MagicMock

        from labctl.actuators.runtime import PrePowerCheckError
        from labctl.mcp_server import sdwire_update

        mock_ctrl_instance = MagicMock()
        power = MagicMock()
        with (
            patch("labctl.sdwire.SDWireController", return_value=mock_ctrl_instance),
            patch("labctl.power.base.PowerController.from_plug", return_value=power),
            patch(
                "labctl.actuators.runtime.check_power_on",
                side_effect=PrePowerCheckError("relay gone"),
            ),
        ):
            result = sdwire_update(
                sbc_name="test-sbc-1",
                partition=1,
                copies=[f"{self.host_dir}/local.bin:kernel.img"],
                reboot=True,
            )

        assert result == "Error: relay gone. Nothing changed."
        power.power_off.assert_not_called()
        mock_ctrl_instance.switch_to_host.assert_not_called()
        mock_ctrl_instance.update_files.assert_not_called()

    def test_sdwire_update_runtime_error(self, mock_manager):
        from unittest.mock import MagicMock

        from labctl.mcp_server import sdwire_update

        mock_ctrl_instance = MagicMock()
        mock_ctrl_instance.update_files.side_effect = RuntimeError("mount failed")
        mock_power = MagicMock()

        with patch("labctl.sdwire.SDWireController", return_value=mock_ctrl_instance):
            with patch(
                "labctl.power.base.PowerController.from_plug",
                return_value=mock_power,
            ):
                result = sdwire_update(
                    sbc_name="test-sbc-1",
                    partition=1,
                    copies=[f"{self.host_dir}/a.bin:b.bin"],
                )

        assert "Error" in result
        assert "mount failed" in result

    def test_sdwire_ls_success(self, board_off):
        from labctl.mcp_server import sdwire_ls

        manager = MagicMock()
        sbc = MagicMock()
        sbc.sdwire.serial_number = "bdgrd_sdwirec_001"
        sbc.sdwire.device_type = "sdwirec"
        manager.get_sbc_by_name.return_value = sbc
        mock_ctrl = MagicMock()
        mock_ctrl.card_on_host.return_value = False  # card on DUT side
        mock_ctrl.list_files.return_value = {
            "entries": [{"path": "/boot", "name": "boot", "type": "dir"}],
            "truncated": False,
            "_truncated": False,
        }

        with patch("labctl.mcp_server._get_manager", return_value=manager):
            with patch("labctl.mcp_server._check_claim", return_value=None):
                with patch("labctl.mcp_server._claim_advisory", return_value=""):
                    with patch(
                        "labctl.sdwire.SDWireController", return_value=mock_ctrl
                    ):
                        result = json.loads(sdwire_ls("test-sbc-1", partition=1))

        assert result["partition"] == 1
        assert result["entries"][0]["path"] == "/boot"
        assert result["_truncated"] is False
        mock_ctrl.switch_to_host.assert_called_once()
        mock_ctrl.switch_to_dut.assert_called_once()

    def test_sdwire_ls_uses_mutating_claim_check(self, board_off):
        from labctl.mcp_server import sdwire_ls

        manager = MagicMock()
        sbc = MagicMock()
        sbc.sdwire.serial_number = "bdgrd_sdwirec_001"
        sbc.sdwire.device_type = "sdwirec"
        manager.get_sbc_by_name.return_value = sbc
        claim_check = MagicMock(return_value=None)
        mock_ctrl = MagicMock()
        mock_ctrl.card_on_host.return_value = False  # card on DUT side
        mock_ctrl.list_files.return_value = {
            "entries": [],
            "truncated": False,
            "_truncated": False,
        }

        with patch("labctl.mcp_server._get_manager", return_value=manager):
            with patch("labctl.mcp_server._check_claim", claim_check):
                with patch("labctl.mcp_server._claim_advisory", return_value=""):
                    with patch(
                        "labctl.sdwire.SDWireController", return_value=mock_ctrl
                    ):
                        with patch("time.sleep") as mock_sleep:
                            sdwire_ls("test-sbc-1", partition=1)

        claim_check.assert_called_once_with(manager, "test-sbc-1", mutating=True)
        # One re-check before treating the card as on the DUT, then wait
        # for it to be readable instead of a fixed sleep.
        mock_sleep.assert_called_once_with(1.0)
        mock_ctrl.wait_for_host.assert_called_once()

    def test_sdwire_ls_rejects_powered_on(self):
        from labctl.mcp_server import sdwire_ls
        from labctl.power.base import PowerState

        manager = MagicMock()
        sbc = MagicMock()
        sbc.sdwire.serial_number = "bdgrd_sdwirec_001"
        sbc.sdwire.device_type = "sdwirec"
        sbc.power_plug = MagicMock()
        manager.get_sbc_by_name.return_value = sbc
        mock_power = MagicMock()
        mock_power.get_state.return_value = PowerState.ON
        mock_ctrl = MagicMock()
        mock_ctrl.card_on_host.return_value = False  # card on DUT side

        with patch("labctl.mcp_server._get_manager", return_value=manager):
            with patch("labctl.mcp_server._check_claim", return_value=None):
                with patch(
                    "labctl.power.base.PowerController.from_plug",
                    return_value=mock_power,
                ):
                    with patch(
                        "labctl.sdwire.SDWireController", return_value=mock_ctrl
                    ):
                        result = json.loads(sdwire_ls("test-sbc-1", partition=1))

        assert result["error"] == "powered_on"
        assert "powered on" in result["message"]
        mock_ctrl.switch_to_host.assert_not_called()

    def test_sdwire_cat_binary_content_error(self, board_off):
        from labctl.mcp_server import sdwire_cat

        manager = MagicMock()
        sbc = MagicMock()
        sbc.sdwire.serial_number = "bdgrd_sdwirec_001"
        sbc.sdwire.device_type = "sdwirec"
        manager.get_sbc_by_name.return_value = sbc
        mock_ctrl = MagicMock()
        mock_ctrl.card_on_host.return_value = False  # card on DUT side
        mock_ctrl.read_file.side_effect = ValueError("binary_content")

        with patch("labctl.mcp_server._get_manager", return_value=manager):
            with patch("labctl.mcp_server._check_claim", return_value=None):
                with patch("labctl.sdwire.SDWireController", return_value=mock_ctrl):
                    result = json.loads(
                        sdwire_cat("test-sbc-1", partition=1, path="/kernel8.img")
                    )

        assert result["error"] == "binary_content"
        assert "base64" in result["suggestion"]
        mock_ctrl.switch_to_dut.assert_called_once()

    def test_sdwire_cat_uses_mutating_claim_check(self, board_off):
        from labctl.mcp_server import sdwire_cat

        manager = MagicMock()
        sbc = MagicMock()
        sbc.sdwire.serial_number = "bdgrd_sdwirec_001"
        sbc.sdwire.device_type = "sdwirec"
        manager.get_sbc_by_name.return_value = sbc
        claim_check = MagicMock(return_value=None)
        mock_ctrl = MagicMock()
        mock_ctrl.card_on_host.return_value = False  # card on DUT side
        mock_ctrl.read_file.return_value = {
            "content": "x",
            "encoding": "text",
            "size": 1,
            "mtime": "2026-04-23T00:00:00Z",
            "mode": "0644",
            "truncated": False,
        }

        with patch("labctl.mcp_server._get_manager", return_value=manager):
            with patch("labctl.mcp_server._check_claim", claim_check):
                with patch("labctl.mcp_server._claim_advisory", return_value=""):
                    with patch(
                        "labctl.sdwire.SDWireController", return_value=mock_ctrl
                    ):
                        with patch("time.sleep") as mock_sleep:
                            sdwire_cat("test-sbc-1", partition=1, path="/file.txt")

        claim_check.assert_called_once_with(manager, "test-sbc-1", mutating=True)
        # One re-check before treating the card as on the DUT, then wait
        # for it to be readable instead of a fixed sleep.
        mock_sleep.assert_called_once_with(1.0)
        mock_ctrl.wait_for_host.assert_called_once()

    def test_sdwire_info_rejects_powered_on(self):
        from labctl.mcp_server import sdwire_info
        from labctl.power.base import PowerState

        manager = MagicMock()
        sbc = MagicMock()
        sbc.sdwire.serial_number = "bdgrd_sdwirec_001"
        sbc.sdwire.device_type = "sdwirec"
        sbc.power_plug = MagicMock()
        manager.get_sbc_by_name.return_value = sbc
        mock_power = MagicMock()
        mock_power.get_state.return_value = PowerState.ON
        mock_ctrl = MagicMock()
        mock_ctrl.card_on_host.return_value = False  # card on DUT side

        with patch("labctl.mcp_server._get_manager", return_value=manager):
            with patch("labctl.mcp_server._check_claim", return_value=None):
                with patch(
                    "labctl.power.base.PowerController.from_plug",
                    return_value=mock_power,
                ):
                    with patch(
                        "labctl.sdwire.SDWireController", return_value=mock_ctrl
                    ):
                        result = json.loads(sdwire_info("test-sbc-1"))

        assert result["error"] == "powered_on"
        assert "powered on" in result["message"]
        mock_ctrl.switch_to_host.assert_not_called()

    def test_sdwire_info_success(self, board_off):
        from labctl.mcp_server import sdwire_info

        manager = MagicMock()
        sbc = MagicMock()
        sbc.sdwire.serial_number = "bdgrd_sdwirec_001"
        sbc.sdwire.device_type = "sdwirec"
        manager.get_sbc_by_name.return_value = sbc
        mock_ctrl = MagicMock()
        mock_ctrl.card_on_host.return_value = False  # card on DUT side
        mock_ctrl.get_disk_info.return_value = {
            "device_total_bytes": 1024,
            "disklabel_type": "msdos",
            "partitions": [],
            "free_space_regions": [],
        }

        with patch("labctl.mcp_server._get_manager", return_value=manager):
            with patch("labctl.mcp_server._check_claim", return_value=None):
                with patch("labctl.mcp_server._claim_advisory", return_value=""):
                    with patch(
                        "labctl.sdwire.SDWireController", return_value=mock_ctrl
                    ):
                        result = json.loads(sdwire_info("test-sbc-1"))

        assert result["device_total_bytes"] == 1024
        assert result["disklabel_type"] == "msdos"
        mock_ctrl.switch_to_host.assert_called_once()
        mock_ctrl.switch_to_dut.assert_called_once()

    def test_sdwire_info_uses_mutating_claim_check(self, board_off):
        from labctl.mcp_server import sdwire_info

        manager = MagicMock()
        sbc = MagicMock()
        sbc.sdwire.serial_number = "bdgrd_sdwirec_001"
        sbc.sdwire.device_type = "sdwirec"
        manager.get_sbc_by_name.return_value = sbc
        claim_check = MagicMock(return_value=None)
        mock_ctrl = MagicMock()
        mock_ctrl.card_on_host.return_value = False  # card on DUT side
        mock_ctrl.get_disk_info.return_value = {
            "device_total_bytes": 1024,
            "disklabel_type": "msdos",
            "partitions": [],
            "free_space_regions": [],
        }

        with patch("labctl.mcp_server._get_manager", return_value=manager):
            with patch("labctl.mcp_server._check_claim", claim_check):
                with patch("labctl.mcp_server._claim_advisory", return_value=""):
                    with patch(
                        "labctl.sdwire.SDWireController", return_value=mock_ctrl
                    ):
                        with patch("time.sleep") as mock_sleep:
                            sdwire_info("test-sbc-1")

        claim_check.assert_called_once_with(manager, "test-sbc-1", mutating=True)
        # One re-check before treating the card as on the DUT, then wait
        # for it to be readable instead of a fixed sleep.
        mock_sleep.assert_called_once_with(1.0)
        mock_ctrl.wait_for_host.assert_called_once()

    def test_sdwire_ls_preserves_json_with_claim_advisory(self, board_off):
        from labctl.mcp_server import sdwire_ls

        manager = MagicMock()
        sbc = MagicMock()
        sbc.sdwire.serial_number = "bdgrd_sdwirec_001"
        sbc.sdwire.device_type = "sdwirec"
        manager.get_sbc_by_name.return_value = sbc
        mock_ctrl = MagicMock()
        mock_ctrl.card_on_host.return_value = False  # card on DUT side
        mock_ctrl.list_files.return_value = {
            "entries": [],
            "truncated": False,
            "_truncated": False,
        }

        with patch("labctl.mcp_server._get_manager", return_value=manager):
            with patch("labctl.mcp_server._check_claim", return_value=None):
                with patch(
                    "labctl.mcp_server._structured_claim_advisory",
                    return_value=[
                        {"requested_by": "other", "reason": "please release"}
                    ],
                ):
                    with patch(
                        "labctl.sdwire.SDWireController", return_value=mock_ctrl
                    ):
                        with patch("time.sleep"):
                            result = json.loads(sdwire_ls("test-sbc-1", partition=1))

        assert result["claim_advisory"] == [
            {"requested_by": "other", "reason": "please release"}
        ]

    def test_sdwire_ls_reports_cleanup_failure(self, board_off):
        from labctl.mcp_server import sdwire_ls

        manager = MagicMock()
        sbc = MagicMock()
        sbc.sdwire.serial_number = "bdgrd_sdwirec_001"
        sbc.sdwire.device_type = "sdwirec"
        manager.get_sbc_by_name.return_value = sbc
        mock_ctrl = MagicMock()
        mock_ctrl.card_on_host.return_value = False  # card on DUT side
        mock_ctrl.list_files.return_value = {
            "entries": [],
            "truncated": False,
            "_truncated": False,
        }
        mock_ctrl.switch_to_dut.side_effect = RuntimeError("switch back failed")

        with patch("labctl.mcp_server._get_manager", return_value=manager):
            with patch("labctl.mcp_server._check_claim", return_value=None):
                with patch("labctl.sdwire.SDWireController", return_value=mock_ctrl):
                    with patch("time.sleep"):
                        result = json.loads(sdwire_ls("test-sbc-1", partition=1))

        assert result["error"] == "cleanup_failed"
        assert "switch back failed" in result["message"]
        assert result["prior_response"]["partition"] == 1

    def test_sdwire_ls_permission_denied(self, board_off):
        from labctl.mcp_server import sdwire_ls

        manager = MagicMock()
        sbc = MagicMock()
        sbc.sdwire.serial_number = "bdgrd_sdwirec_001"
        sbc.sdwire.device_type = "sdwirec"
        manager.get_sbc_by_name.return_value = sbc
        mock_ctrl = MagicMock()
        mock_ctrl.card_on_host.return_value = False  # card on DUT side
        mock_ctrl.list_files.side_effect = PermissionError("/root")

        with patch("labctl.mcp_server._get_manager", return_value=manager):
            with patch("labctl.mcp_server._check_claim", return_value=None):
                with patch("labctl.sdwire.SDWireController", return_value=mock_ctrl):
                    with patch("time.sleep"):
                        result = json.loads(sdwire_ls("test-sbc-1", partition=1))

        assert result["error"] == "permission_denied"

    def test_sdwire_cat_permission_denied(self, board_off):
        from labctl.mcp_server import sdwire_cat

        manager = MagicMock()
        sbc = MagicMock()
        sbc.sdwire.serial_number = "bdgrd_sdwirec_001"
        sbc.sdwire.device_type = "sdwirec"
        manager.get_sbc_by_name.return_value = sbc
        mock_ctrl = MagicMock()
        mock_ctrl.card_on_host.return_value = False  # card on DUT side
        mock_ctrl.read_file.side_effect = PermissionError("/etc/shadow")

        with patch("labctl.mcp_server._get_manager", return_value=manager):
            with patch("labctl.mcp_server._check_claim", return_value=None):
                with patch("labctl.sdwire.SDWireController", return_value=mock_ctrl):
                    with patch("time.sleep"):
                        result = json.loads(
                            sdwire_cat("test-sbc-1", partition=1, path="/etc/shadow")
                        )

        assert result["error"] == "permission_denied"


class TestSdwireReadToolsAreReadOnly:
    """sdwire_ls/cat/info never leave a lasting change or touch a live board.

    Backs their read_only=True annotation (see _sdwire_read_access).
    """

    @staticmethod
    def _sbc(power_plug=True):
        sbc = MagicMock()
        sbc.sdwire.serial_number = "bdgrd_sdwirec_001"
        sbc.sdwire.device_type = "sdwirec"
        if not power_plug:
            sbc.power_plug = None
        return sbc

    @staticmethod
    def _ctrl(on_host):
        ctrl = MagicMock()
        ctrl.card_on_host.return_value = on_host
        ctrl.list_files.return_value = {
            "entries": [],
            "truncated": False,
            "_truncated": False,
        }
        return ctrl

    def _ls(self, sbc, ctrl, power=None):
        """Call sdwire_ls with the given SBC, controller and power controller."""
        from contextlib import ExitStack

        from labctl.mcp_server import sdwire_ls

        manager = MagicMock()
        manager.get_sbc_by_name.return_value = sbc
        with ExitStack() as stack:
            stack.enter_context(
                patch("labctl.mcp_server._get_manager", return_value=manager)
            )
            stack.enter_context(
                patch("labctl.mcp_server._check_claim", return_value=None)
            )
            stack.enter_context(
                patch("labctl.sdwire.SDWireController", return_value=ctrl)
            )
            stack.enter_context(patch("time.sleep"))
            if power is not None:
                stack.enter_context(
                    patch("labctl.power.base.PowerController.from_plug", **power)
                )
            return json.loads(sdwire_ls("test-sbc-1", partition=1))

    @staticmethod
    def _state(state):
        power = MagicMock()
        power.get_state.return_value = state
        return {"return_value": power}

    def test_card_already_on_host_is_read_in_place(self):
        """Card in host mode: read it, never switch, regardless of power."""
        from labctl.power.base import PowerState

        ctrl = self._ctrl(on_host=True)
        result = self._ls(self._sbc(), ctrl, power=self._state(PowerState.ON))

        assert "entries" in result
        ctrl.switch_to_host.assert_not_called()
        ctrl.switch_to_dut.assert_not_called()  # left in host mode

    def test_card_still_initialising_on_host_is_rechecked(self):
        """Review #4 finding: switched to host by another process moments ago.

        The first probe says "not on host" (card still initialising); the
        re-check sees it. It must be read in place, never switched to DUT.
        """
        from labctl.power.base import PowerState

        ctrl = self._ctrl(on_host=False)
        ctrl.card_on_host.side_effect = [False, True]
        result = self._ls(self._sbc(), ctrl, power=self._state(PowerState.OFF))

        assert "entries" in result
        ctrl.switch_to_host.assert_not_called()
        ctrl.switch_to_dut.assert_not_called()

    def test_board_off_switches_and_restores(self):
        from labctl.power.base import PowerState

        ctrl = self._ctrl(on_host=False)
        result = self._ls(self._sbc(), ctrl, power=self._state(PowerState.OFF))

        assert "entries" in result
        ctrl.switch_to_host.assert_called_once()
        ctrl.switch_to_dut.assert_called_once()

    def test_no_power_plug_refuses(self):
        """Previously failed open and switched; now refuses (power unknown)."""
        ctrl = self._ctrl(on_host=False)
        result = self._ls(self._sbc(power_plug=False), ctrl)

        assert result["error"] == "power_unknown"
        assert "no power plug" in result["message"]
        assert "sdwire_to_host" in result["message"]
        ctrl.switch_to_host.assert_not_called()

    def test_unreadable_plug_refuses(self):
        """Previously failed open and switched; now refuses (power unknown)."""
        ctrl = self._ctrl(on_host=False)
        power = {"side_effect": ConnectionError("plug unreachable")}
        result = self._ls(self._sbc(), ctrl, power=power)

        assert result["error"] == "power_unknown"
        assert "plug unreachable" in result["message"]
        ctrl.switch_to_host.assert_not_called()

    def test_unknown_power_state_refuses(self):
        from labctl.power.base import PowerState

        ctrl = self._ctrl(on_host=False)
        result = self._ls(self._sbc(), ctrl, power=self._state(PowerState.UNKNOWN))

        assert result["error"] == "power_unknown"
        ctrl.switch_to_host.assert_not_called()

    def test_annotated_read_only(self):
        from labctl.mcp_server import TOOL_ANNOTATIONS

        for name in ("sdwire_ls", "sdwire_cat", "sdwire_hash", "sdwire_info"):
            ann = TOOL_ANNOTATIONS[name]
            assert ann.read_only_hint is True, name
            assert ann.destructive_hint is False, name


@pytest.fixture
def host_paths(tmp_path):
    """A real directory layout plus a config allowlisting only `allowed/`.

    Yields (allowed_dir, outside_dir, config); `_get_config` is patched.
    """
    from labctl.core.config import Config

    allowed = tmp_path / "allowed"
    outside = tmp_path / "outside"
    allowed.mkdir()
    outside.mkdir()
    config = Config()
    config.mcp.allowed_read_paths = [str(allowed)]
    config.mcp.allowed_write_paths = [str(allowed / "out")]
    with patch("labctl.mcp_server._get_config", return_value=config):
        yield allowed, outside, config


class TestHostPathAllowlist:
    """_resolve_host_path: deny-all default, realpath before prefix check."""

    def test_disabled_when_allowlist_empty(self):
        from labctl.core.config import Config
        from labctl.mcp_server import _resolve_host_path

        with patch("labctl.mcp_server._get_config", return_value=Config()):
            resolved, err = _resolve_host_path("/var/lib/labctl/images/x.img", "read")

        assert resolved is None
        assert "disabled" in err and "mcp.allowed_read_paths" in err

    def test_inside_allowed_dir(self, host_paths):
        from labctl.mcp_server import _resolve_host_path

        allowed, _, _ = host_paths
        resolved, err = _resolve_host_path(str(allowed / "img.img"), "read")

        assert err is None
        assert resolved == os.path.realpath(allowed / "img.img")

    def test_outside_allowed_dir(self, host_paths):
        from labctl.mcp_server import _resolve_host_path

        _, outside, _ = host_paths
        resolved, err = _resolve_host_path(str(outside / "secret"), "read")

        assert resolved is None and "outside mcp.allowed_read_paths" in err

    def test_write_dir_file_in_the_way(self, host_paths):
        """A regular file where the output directory should be is reported
        as such, not as a possible race."""
        from labctl.mcp_server import _open_host_write_dir

        allowed, _, _ = host_paths
        (allowed / "out").mkdir()
        (allowed / "out" / "run").write_text("x")
        fd, resolved, err = _open_host_write_dir(str(allowed / "out" / "run"))
        assert fd is None and resolved is None
        assert err.startswith("Error: not a directory:")

    def test_write_dir_missing_parents_created(self, host_paths):
        from labctl.mcp_server import _open_host_write_dir

        allowed, _, _ = host_paths
        fd, resolved, err = _open_host_write_dir(str(allowed / "out" / "a" / "b"))
        assert err is None
        os.close(fd)
        assert (allowed / "out" / "a" / "b").is_dir()

    def test_relative_path_rejected(self, host_paths):
        from labctl.mcp_server import _resolve_host_path

        resolved, err = _resolve_host_path("img.img", "read")

        assert resolved is None and "absolute" in err

    def test_dotdot_escape_rejected(self, host_paths):
        from labctl.mcp_server import _resolve_host_path

        allowed, _, _ = host_paths
        sneaky = f"{allowed}/../outside/secret"
        resolved, err = _resolve_host_path(sneaky, "read")

        assert resolved is None and "outside" in err

    def test_symlink_escape_rejected(self, host_paths):
        """A link inside the allowed dir that points outside is refused."""
        from labctl.mcp_server import _resolve_host_path

        allowed, outside, _ = host_paths
        (outside / "secret").write_text("x")
        (allowed / "link").symlink_to(outside / "secret")

        resolved, err = _resolve_host_path(str(allowed / "link"), "read")

        assert resolved is None and "outside" in err

    def test_nul_byte_refused_cleanly(self, host_paths):
        """realpath() raises ValueError on NUL; must be a normal refusal."""
        from labctl.mcp_server import _resolve_host_path

        allowed, _, _ = host_paths
        resolved, err = _resolve_host_path(f"{allowed}/a\0b.img", "read")

        assert resolved is None and "NUL" in err

    def test_open_errors_say_what_happened(self, host_paths):
        """Missing / unreadable files get precise messages, not "may have
        changed since it was checked" (that's for a swapped symlink)."""
        from labctl.mcp_server import _open_host_read

        allowed, _, _ = host_paths
        _, err = _open_host_read(str(allowed / "missing.img"))
        assert "file not found" in err

        locked = allowed / "locked.img"
        locked.write_text("x")
        locked.chmod(0o000)
        try:
            if not os.access(locked, os.R_OK):  # not root
                _, err = _open_host_read(str(locked))
                assert "permission denied" in err
        finally:
            locked.chmod(0o644)

    def test_refusal_does_not_reveal_symlink_target(self, host_paths):
        """Review #2 of #14: the error must not echo the realpath, or a
        client could map symlink targets anywhere on the host."""
        from labctl.mcp_server import _resolve_host_path

        allowed, outside, _ = host_paths
        hidden = outside / "hidden-target-name"
        hidden.write_text("x")
        probe = outside / "probe-link"
        probe.symlink_to(hidden)

        _, err = _resolve_host_path(str(probe), "read")

        assert "hidden-target-name" not in err
        assert str(probe) in err  # the caller's own input is fine to repeat

    def test_sibling_prefix_not_confused(self, host_paths):
        """`<allowed>-evil` shares a string prefix but is not inside."""
        from labctl.mcp_server import _resolve_host_path

        allowed, _, _ = host_paths
        evil = allowed.parent / (allowed.name + "-evil")
        evil.mkdir()

        resolved, err = _resolve_host_path(str(evil / "f"), "read")

        assert resolved is None

    def test_read_and_write_lists_are_separate(self, host_paths):
        """Reading is allowed in allowed/, writing only in allowed/out."""
        from labctl.mcp_server import _resolve_host_path

        allowed, _, _ = host_paths
        assert _resolve_host_path(str(allowed / "f"), "write")[0] is None
        assert _resolve_host_path(str(allowed / "out" / "f"), "write")[1] is None


class TestHostPathEnforcementInTools:
    """Each tool refuses an out-of-allowlist path before touching hardware."""

    def test_flash_image_refuses_before_power_or_mux(self, mock_manager, host_paths):
        from labctl.mcp_server import flash_image

        _, outside, _ = host_paths
        ctrl, power = MagicMock(), MagicMock()
        with (
            patch("labctl.sdwire.SDWireController", return_value=ctrl),
            patch("labctl.power.base.PowerController.from_plug", return_value=power),
        ):
            result = flash_image("test-sbc-1", image_path=str(outside / "x.img"))

        assert "outside mcp.allowed_read_paths" in result
        power.power_off.assert_not_called()
        ctrl.switch_to_host.assert_not_called()
        ctrl.flash_image.assert_not_called()

    def test_flash_image_post_flash_source_checked(self, mock_manager, host_paths):
        from labctl.mcp_server import flash_image

        allowed, outside, _ = host_paths
        (allowed / "ok.img").write_bytes(b"\0")
        ctrl = MagicMock()
        with patch("labctl.sdwire.SDWireController", return_value=ctrl):
            result = flash_image(
                "test-sbc-1",
                image_path=str(allowed / "ok.img"),
                post_flash_copies=[f"{outside}/evil.bin:config.txt"],
            )

        assert "outside mcp.allowed_read_paths" in result
        ctrl.switch_to_host.assert_not_called()

    def test_flash_image_reads_resolved_path_but_keeps_format_name(
        self, mock_manager, host_paths
    ):
        """Review #1 of #14: `latest.img.xz` -> `build-4711` (no extension).

        The checked (resolved) file is what gets read, but the format must
        follow the name the caller gave, or this would fail with
        "Unsupported image format" (or write xz data raw).
        """
        from labctl.mcp_server import flash_image

        allowed, _, _ = host_paths
        (allowed / "build-4711").write_bytes(b"\0")
        (allowed / "latest.img.xz").symlink_to(allowed / "build-4711")
        ctrl = MagicMock()
        ctrl.get_block_device.return_value = "/dev/sdx"
        seen = {}

        def fake_flash(path, image_fd=None, **kwargs):
            # The tool closes the fd afterwards; inspect it during the call.
            seen["ino"] = os.fstat(image_fd).st_ino
            return {
                "block_device": "/dev/sdx",
                "bytes_written": 1,
                "elapsed_seconds": 0,
            }

        ctrl.flash_image.side_effect = fake_flash
        with (
            patch("labctl.sdwire.SDWireController", return_value=ctrl),
            patch("labctl.power.base.PowerController.from_plug"),
            patch("time.sleep"),
        ):
            flash_image("test-sbc-1", image_path=str(allowed / "latest.img.xz"))

        (path_arg,), kwargs = ctrl.flash_image.call_args
        assert path_arg == str(allowed / "latest.img.xz")  # name -> format
        assert seen["ino"] == os.stat(allowed / "build-4711").st_ino

    def test_symlinked_copy_source_keeps_callers_name(self, mock_manager, host_paths):
        """Review #1 of #14: `Image` -> `Image-6.1.55-g1a2b` copied into `/`
        must land as `Image` (the board boots `Image`), while the resolved
        file is what's read."""
        from labctl.mcp_server import sdwire_update

        allowed, _, _ = host_paths
        (allowed / "Image-6.1.55-g1a2b").write_bytes(b"\0")
        (allowed / "Image").symlink_to(allowed / "Image-6.1.55-g1a2b")
        ctrl = MagicMock()
        seen = {}

        def fake_update(partition, pairs, **kwargs):
            seen["pairs"] = [(os.fstat(fd).st_ino, dest) for fd, dest in pairs]
            seen["names"] = kwargs["source_names"]
            return {"copied": ["/"], "renamed": [], "deleted": []}

        ctrl.update_files.side_effect = fake_update
        with (
            patch("labctl.sdwire.SDWireController", return_value=ctrl),
            patch("labctl.power.base.PowerController.from_plug"),
            patch("time.sleep"),
        ):
            sdwire_update("test-sbc-1", partition=1, copies=[f"{allowed}/Image:/"])

        target_ino = os.stat(allowed / "Image-6.1.55-g1a2b").st_ino
        assert seen["pairs"] == [(target_ino, "/")]
        assert seen["names"] == ["Image"]

    def test_boot_test_deploy_keeps_callers_name(self, mock_manager, host_paths):
        from labctl.mcp_server import boot_test

        allowed, _, _ = host_paths
        (allowed / "k-123").write_bytes(b"\0")
        (allowed / "kernel.img").symlink_to(allowed / "k-123")
        ctrl = MagicMock()
        captured = {}

        def fake_update(partition, pairs, **kwargs):
            captured["pairs"] = [(os.fstat(fd).st_ino, dest) for fd, dest in pairs]
            captured["names"] = kwargs["source_names"]

        ctrl.update_files.side_effect = fake_update

        def fake_run_boot_test(**kwargs):
            kwargs["deploy_fn"]()  # exercise the deploy closure
            captured.update(kwargs)
            return MagicMock(format_summary=lambda: "ok")

        with (
            patch("labctl.sdwire.SDWireController", return_value=ctrl),
            patch("labctl.serial.boot_test.run_boot_test", fake_run_boot_test),
            patch("labctl.power.base.PowerController.from_plug"),
            patch("time.sleep"),
        ):
            boot_test(
                "test-sbc-1",
                expect_pattern="ok",
                image=str(allowed / "kernel.img"),
                dest="/",
            )

        assert captured["pairs"] == [(os.stat(allowed / "k-123").st_ino, "/")]
        assert captured["names"] == ["kernel.img"]
        assert captured["image"] == str(allowed / "kernel.img")  # for reporting

    @pytest.mark.parametrize("power_off_ok", [True, False])
    def test_boot_test_deploy_powers_off_before_switching_the_card(
        self, mock_manager, host_paths, power_off_ok
    ):
        """The card never leaves a running board; if the board can't be
        switched off, nothing is deployed."""
        from labctl.mcp_server import boot_test

        allowed, _, _ = host_paths
        (allowed / "kernel.img").write_bytes(b"\0")
        events = []
        ctrl, power = MagicMock(), MagicMock()
        ctrl.switch_to_host.side_effect = lambda: events.append("host")
        power.power_off.side_effect = lambda: events.append("off") or power_off_ok

        def fake_run_boot_test(**kwargs):
            kwargs["deploy_fn"]()
            return MagicMock(format_summary=lambda: "ok")

        with (
            patch("labctl.sdwire.SDWireController", return_value=ctrl),
            patch("labctl.serial.boot_test.run_boot_test", fake_run_boot_test),
            patch("labctl.power.base.PowerController.from_plug", return_value=power),
            patch("labctl.actuators.runtime.check_power_on"),
            patch("time.sleep"),
        ):
            result = boot_test(
                "test-sbc-1",
                expect_pattern="ok",
                image=str(allowed / "kernel.img"),
                dest="/",
            )

        if power_off_ok:
            assert events == ["off", "host"]
            ctrl.update_files.assert_called_once()
        else:
            assert result.startswith("Error: could not power off 'test-sbc-1'")
            assert "nothing was written to the card" in result
            assert events == ["off"]
            ctrl.update_files.assert_not_called()

    @pytest.mark.parametrize("tool", ["flash_image", "sdwire_update"])
    @pytest.mark.parametrize("failure", ["false", "raises"])
    def test_sd_write_refused_when_power_off_fails(
        self, mock_manager, host_paths, tool, failure
    ):
        """The card is never switched away from a board that may be running
        (both tools used to carry on after a failed power-off)."""
        from labctl import mcp_server

        allowed, _, _ = host_paths
        (allowed / "image.img").write_bytes(b"\0")
        ctrl, power = MagicMock(), MagicMock()
        if failure == "false":
            power.power_off.return_value = False
        else:
            power.power_off.side_effect = OSError("plug unreachable")
        with (
            patch("labctl.sdwire.SDWireController", return_value=ctrl),
            patch("labctl.power.base.PowerController.from_plug", return_value=power),
            patch("time.sleep"),
        ):
            if tool == "flash_image":
                result = mcp_server.flash_image(
                    "test-sbc-1", image_path=str(allowed / "image.img")
                )
            else:
                result = mcp_server.sdwire_update(
                    "test-sbc-1", partition=1, copies=[f"{allowed}/image.img:/"]
                )

        assert result.startswith("Error: could not power off 'test-sbc-1'"), result
        assert "nothing was written to the card" in result
        ctrl.switch_to_host.assert_not_called()
        ctrl.flash_image.assert_not_called()
        ctrl.update_files.assert_not_called()

    @pytest.mark.parametrize("failure", [RuntimeError, OSError])
    def test_boot_test_deploy_failure_after_power_off(
        self, mock_manager, host_paths, failure
    ):
        """One Error result (no exception) that hands the card back and says
        the board was left off."""
        from labctl.mcp_server import boot_test

        allowed, _, _ = host_paths
        (allowed / "kernel.img").write_bytes(b"\0")
        ctrl = MagicMock()
        ctrl.update_files.side_effect = failure("mount failed")

        def fake_run_boot_test(**kwargs):
            kwargs["deploy_fn"]()
            return MagicMock(format_summary=lambda: "ok")

        with (
            patch("labctl.sdwire.SDWireController", return_value=ctrl),
            patch("labctl.serial.boot_test.run_boot_test", fake_run_boot_test),
            patch("labctl.power.base.PowerController.from_plug"),
            patch("labctl.actuators.runtime.check_power_on"),
            patch("labctl.actuators.runtime.boards_on_plug", lambda m, sbc: [sbc]),
            patch("time.sleep"),
        ):
            result = boot_test(
                "test-sbc-1",
                expect_pattern="ok",
                image=str(allowed / "kernel.img"),
                dest="/",
            )

        assert result.startswith("Error: deploy to 'test-sbc-1' failed: mount failed")
        assert "'test-sbc-1' was left powered off" in result
        ctrl.switch_to_dut.assert_called_once()

    def test_sdwire_update_refuses_before_power_off(self, mock_manager, host_paths):
        from labctl.mcp_server import sdwire_update

        _, outside, _ = host_paths
        ctrl, power = MagicMock(), MagicMock()
        with (
            patch("labctl.sdwire.SDWireController", return_value=ctrl),
            patch("labctl.power.base.PowerController.from_plug", return_value=power),
        ):
            result = sdwire_update(
                "test-sbc-1", partition=1, copies=[f"{outside}/x.bin:kernel.img"]
            )

        assert "outside mcp.allowed_read_paths" in result
        power.power_off.assert_not_called()
        ctrl.switch_to_host.assert_not_called()
        ctrl.update_files.assert_not_called()

    def test_sdwire_update_deny_all_by_default(self, mock_manager):
        from labctl.core.config import Config
        from labctl.mcp_server import sdwire_update

        ctrl = MagicMock()
        with (
            patch("labctl.mcp_server._get_config", return_value=Config()),
            patch("labctl.sdwire.SDWireController", return_value=ctrl),
        ):
            result = sdwire_update(
                "test-sbc-1", partition=1, copies=["/srv/x.bin:kernel.img"]
            )

        assert "disabled" in result
        ctrl.switch_to_host.assert_not_called()

    def test_sdwire_update_rename_and_delete_need_no_host_paths(self, mock_manager):
        """Renames/deletes act only on the SD card: no allowlist required."""
        from labctl.core.config import Config
        from labctl.mcp_server import sdwire_update

        ctrl = MagicMock()
        ctrl.update_files.return_value = {
            "copied": [],
            "renamed": ["a->b"],
            "deleted": ["c"],
        }
        with (
            patch("labctl.mcp_server._get_config", return_value=Config()),
            patch("labctl.sdwire.SDWireController", return_value=ctrl),
            patch("labctl.power.base.PowerController.from_plug"),
            patch("time.sleep"),
        ):
            result = sdwire_update(
                "test-sbc-1", partition=1, renames=["a:b"], deletes=["c"]
            )

        assert "Renamed" in result and "Deleted" in result

    def test_boot_test_output_dir_must_be_writable_path(self, mock_manager, host_paths):
        from labctl.mcp_server import boot_test

        allowed, _, _ = host_paths
        with patch("labctl.serial.boot_test.run_boot_test") as run:
            # allowed/ is readable but only allowed/out is writable
            result = boot_test(
                "test-sbc-1", expect_pattern="ok", output_dir=str(allowed / "logs")
            )

        assert "outside mcp.allowed_write_paths" in result
        run.assert_not_called()

    def test_boot_test_image_checked(self, mock_manager, host_paths):
        from labctl.mcp_server import boot_test

        _, outside, _ = host_paths
        with patch("labctl.serial.boot_test.run_boot_test") as run:
            result = boot_test(
                "test-sbc-1",
                expect_pattern="ok",
                image=str(outside / "k.img"),
                dest="kernel.img",
            )

        assert "outside mcp.allowed_read_paths" in result
        run.assert_not_called()


# ---------------------------------------------------------------------------
# Serial I/O Tool tests
# ---------------------------------------------------------------------------


class TestMcpSerialTools:
    """Tests for MCP serial capture and send tools."""

    def test_serial_capture_sbc_not_found(self, mock_manager):
        from labctl.mcp_server import serial_capture

        result = serial_capture(port_name="nonexistent")
        assert "Error" in result

    def test_serial_capture_no_tcp_port(self, mock_manager):
        """Test capture on port with no TCP port configured."""
        from labctl.mcp_server import serial_capture

        # test-sbc-2 has no serial ports at all
        result = serial_capture(port_name="test-sbc-2")
        assert "Error" in result

    def test_serial_capture_by_alias(self, mock_manager):
        """Test capture resolves port by alias."""
        from labctl.mcp_server import serial_capture
        from labctl.serial.capture import CaptureResult

        mock_result = CaptureResult(
            output="boot output",
            lines=1,
            pattern_matched=True,
            elapsed_seconds=5.0,
        )

        with patch(
            "labctl.serial.capture.capture_serial_output",
            return_value=mock_result,
        ):
            result = serial_capture(
                port_name="sbc1-console",
                timeout=10.0,
                until_pattern="boot",
            )

        assert "boot output" in result
        assert "matched" in result

    def test_serial_capture_by_sbc_name(self, mock_manager):
        """Test capture resolves port by SBC name (console fallback)."""
        from labctl.mcp_server import serial_capture
        from labctl.serial.capture import CaptureResult

        mock_result = CaptureResult(
            output="hello",
            lines=1,
            pattern_matched=False,
            elapsed_seconds=15.0,
        )

        with patch(
            "labctl.serial.capture.capture_serial_output",
            return_value=mock_result,
        ):
            result = serial_capture(port_name="test-sbc-1", timeout=15.0)

        assert "hello" in result
        assert "timeout" in result

    def test_serial_capture_refuses_a_negative_tail(self, mock_manager):
        from labctl.mcp_server import serial_capture

        with patch("labctl.serial.capture.socket.socket") as sock:
            result = serial_capture(port_name="sbc1-console", tail=-20)
        assert result == "Error: tail can't be negative (got -20)"
        sock.assert_not_called()

    def test_serial_capture_connection_error(self, mock_manager):
        """Test capture handles connection errors."""
        from labctl.mcp_server import serial_capture

        with patch(
            "labctl.serial.capture.capture_serial_output",
            side_effect=RuntimeError("Connection refused"),
        ):
            result = serial_capture(port_name="sbc1-console")

        assert "Error" in result
        assert "Connection refused" in result

    def test_serial_send_sbc_not_found(self, mock_manager):
        from labctl.mcp_server import serial_send

        result = serial_send(port_name="nonexistent", data="hello")
        assert "Error" in result

    def test_serial_send_success(self, mock_manager):
        """Test send resolves port and sends data."""
        from labctl.mcp_server import serial_send
        from labctl.serial.capture import SendResult

        mock_result = SendResult(sent=True, bytes_sent=7)

        with patch(
            "labctl.serial.capture.send_serial_data",
            return_value=mock_result,
        ):
            result = serial_send(
                port_name="sbc1-console",
                data="hello",
            )

        assert "7 bytes" in result

    def test_serial_send_with_capture(self, mock_manager):
        """Test send with capture returns captured output."""
        from labctl.mcp_server import serial_send
        from labctl.serial.capture import CaptureResult, SendResult

        mock_result = SendResult(
            sent=True,
            bytes_sent=7,
            capture=CaptureResult(
                output="response",
                lines=1,
                pattern_matched=True,
                elapsed_seconds=2.0,
            ),
        )

        with patch(
            "labctl.serial.capture.send_serial_data",
            return_value=mock_result,
        ):
            result = serial_send(
                port_name="sbc1-console",
                data="cmd",
                capture_timeout=5.0,
                capture_until="resp.*",
            )

        assert "response" in result
        assert "pattern 'resp.*' matched" in result  # not 'None' (#137)

    @pytest.mark.parametrize(
        "kwargs,expected",
        [
            ({"data": "boot"}, [b"boot\r\n"]),
            ({"data": "boot", "newline": False}, [b"boot"]),
            ({"keys": ["F11"]}, [b"\x1b[23~"]),  # no newline after keys
            ({"keys": ["ESC"]}, [b"\x1b"]),
            # One part per key, so the console sees a pause after a lone ESC.
            ({"keys": ["ESC", "Down", "Enter"]}, [b"\x1b", b"\x1b[B", b"\r"]),
            ({"data": "ls", "keys": ["Enter"]}, [b"ls", b"\r"]),
            ({"keys": ["^C"], "newline": True}, [b"\x03", b"\r\n"]),
            ({"data_hex": "1b5b32337e"}, [b"\x1b[23~"]),
            ({}, [b"\r\n"]),  # a bare Enter, as before
            ({"data": "", "newline": False}, []),  # nothing sent, as before
            ({"keys": []}, []),  # keys given (if empty): no newline
            ({"data_hex": "1b", "newline": True}, [b"\x1b", b"\r\n"]),
            ({"data_hex": ""}, []),
        ],
    )
    def test_serial_send_payload(self, mock_manager, kwargs, expected):
        """Named keys and hex reach the wire as bytes (#33)."""
        from labctl.mcp_server import serial_send
        from labctl.serial.capture import SendResult

        with patch(
            "labctl.serial.capture.send_serial_data",
            return_value=SendResult(sent=True, bytes_sent=len(expected)),
        ) as send:
            serial_send(port_name="sbc1-console", **kwargs)
        assert send.call_args.kwargs["data"] == expected
        assert send.call_args.kwargs["newline"] is False

    @pytest.mark.parametrize(
        "kwargs,message",
        [
            ({"keys": ["F13"]}, "unknown key"),
            ({"data_hex": "1b5"}, "data_hex must be"),
            ({"data": "x", "data_hex": "1b"}, "can't be combined"),
            ({"keys": ["ESC"], "data_hex": "1b"}, "can't be combined"),
        ],
    )
    def test_serial_send_bad_payload_sends_nothing(self, mock_manager, kwargs, message):
        from labctl.mcp_server import serial_send

        with patch("labctl.serial.capture.send_serial_data") as send:
            result = serial_send(port_name="sbc1-console", **kwargs)
        assert result.startswith("Error: ") and message in result
        send.assert_not_called()

    def test_serial_send_connection_error(self, mock_manager):
        """Test send handles connection errors."""
        from labctl.mcp_server import serial_send

        with patch(
            "labctl.serial.capture.send_serial_data",
            side_effect=RuntimeError("Connection refused"),
        ):
            result = serial_send(port_name="sbc1-console", data="hello")

        assert "Error" in result


# ---------------------------------------------------------------------------
# Flash Image Tool tests
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("allow_tmp_host_paths")
@pytest.mark.usefixtures("no_sleep")
class TestMcpFlashImage:
    """Tests for MCP flash_image tool."""

    def test_flash_image_sbc_not_found(self, mock_manager):
        from labctl.mcp_server import flash_image

        result = flash_image(
            sbc_name="nonexistent", image_path=f"{self.host_dir}/test.img"
        )
        assert "Error" in result
        assert "not found" in result

    def test_flash_image_no_sdwire(self, mock_manager):
        from labctl.mcp_server import flash_image

        result = flash_image(
            sbc_name="test-sbc-2", image_path=f"{self.host_dir}/test.img"
        )
        assert "Error" in result
        assert "No SDWire" in result

    def test_flash_image_success(self, mock_manager):
        from unittest.mock import MagicMock

        from labctl.mcp_server import flash_image

        mock_ctrl = MagicMock()
        mock_ctrl.get_block_device.return_value = "/dev/sdb"
        mock_ctrl.flash_image.return_value = {
            "bytes_written": 1024000,
            "elapsed_seconds": 5.0,
            "block_device": "/dev/sdb",
        }

        with patch("labctl.sdwire.SDWireController", return_value=mock_ctrl):
            with patch("labctl.power.base.PowerController.from_plug") as mock_power:
                mock_power.return_value = MagicMock()
                result = flash_image(
                    sbc_name="test-sbc-1",
                    image_path=f"{self.host_dir}/test.img",
                )

        assert "Flashed" in result
        assert "1024000" in result
        mock_ctrl.switch_to_host.assert_called_once()
        mock_ctrl.switch_to_dut.assert_called_once()

    def test_flash_image_with_reboot(self, mock_manager):
        from unittest.mock import MagicMock

        from labctl.mcp_server import flash_image

        mock_ctrl = MagicMock()
        mock_ctrl.get_block_device.return_value = "/dev/sdb"
        mock_ctrl.flash_image.return_value = {
            "bytes_written": 1024,
            "elapsed_seconds": 1.0,
            "block_device": "/dev/sdb",
        }

        mock_power_inst = MagicMock()
        with patch("labctl.sdwire.SDWireController", return_value=mock_ctrl):
            with patch(
                "labctl.power.base.PowerController.from_plug",
                return_value=mock_power_inst,
            ):
                result = flash_image(
                    sbc_name="test-sbc-1",
                    image_path=f"{self.host_dir}/test.img",
                    reboot=True,
                )

        assert "Powered on" in result
        mock_power_inst.power_on.assert_called_once()

    def test_flash_image_reboot_relay_failure_is_reported(self, mock_manager):
        from unittest.mock import MagicMock

        from labctl.actuators.runtime import ActuationError
        from labctl.mcp_server import flash_image

        mock_ctrl = MagicMock()
        mock_ctrl.get_block_device.return_value = "/dev/sdb"
        mock_ctrl.flash_image.return_value = {
            "bytes_written": 1024,
            "elapsed_seconds": 1.0,
            "block_device": "/dev/sdb",
        }
        mock_power_inst = MagicMock()
        with (
            patch("labctl.sdwire.SDWireController", return_value=mock_ctrl),
            patch(
                "labctl.power.base.PowerController.from_plug",
                return_value=mock_power_inst,
            ),
            patch(
                "labctl.actuators.runtime.apply_pre_power_bindings",
                side_effect=ActuationError("relay gone"),
            ),
        ):
            result = flash_image(
                sbc_name="test-sbc-1",
                image_path=f"{self.host_dir}/test.img",
                reboot=True,
            )

        assert result.startswith(
            "Error: test-sbc-1 not powered on: relay gone. Flashed "
        )
        mock_power_inst.power_on.assert_not_called()

    def test_flash_image_reboot_relay_checked_up_front(self, mock_manager):
        from unittest.mock import MagicMock

        from labctl.actuators.runtime import PrePowerCheckError
        from labctl.mcp_server import flash_image

        mock_ctrl = MagicMock()
        power = MagicMock()
        with (
            patch("labctl.sdwire.SDWireController", return_value=mock_ctrl),
            patch("labctl.power.base.PowerController.from_plug", return_value=power),
            patch(
                "labctl.actuators.runtime.check_power_on",
                side_effect=PrePowerCheckError("relay gone"),
            ),
        ):
            result = flash_image(
                sbc_name="test-sbc-1",
                image_path=f"{self.host_dir}/test.img",
                reboot=True,
            )

        assert result == "Error: relay gone. Nothing changed."
        power.power_off.assert_not_called()
        mock_ctrl.flash_image.assert_not_called()

    def test_flash_image_queued_when_the_server_stops_changes_nothing(
        self, mock_manager, monkeypatch
    ):
        from labctl.mcp_server import flash_image
        from labctl.sdwire import writer

        monkeypatch.setattr(writer, "stopping", "the server is shutting down")
        with (
            patch("labctl.sdwire.SDWireController") as ctrl,
            patch(
                "labctl.sdwire.power_guard.power_off_before_host_switch"
            ) as power_off,
        ):
            result = flash_image(
                sbc_name="test-sbc-1", image_path=f"{self.host_dir}/test.img"
            )
        assert result == "Error: the server is shutting down. Nothing changed."
        power_off.assert_not_called()
        ctrl.return_value.switch_to_host.assert_not_called()

    def test_flash_image_no_block_device(self, mock_manager):
        from unittest.mock import MagicMock

        from labctl.mcp_server import flash_image

        mock_ctrl = MagicMock()
        mock_ctrl.get_block_device.return_value = None

        with patch("labctl.sdwire.SDWireController", return_value=mock_ctrl):
            with patch("labctl.power.base.PowerController.from_plug"):
                result = flash_image(
                    sbc_name="test-sbc-1",
                    image_path=f"{self.host_dir}/test.img",
                )

        assert "Error" in result
        assert "Block device not found" in result

    def test_flash_image_flash_error_leaves_on_host(self, mock_manager):
        from unittest.mock import MagicMock

        from labctl.mcp_server import flash_image

        mock_ctrl = MagicMock()
        mock_ctrl.get_block_device.return_value = "/dev/sdb"
        mock_ctrl.flash_image.side_effect = RuntimeError("dd failed")

        with patch("labctl.sdwire.SDWireController", return_value=mock_ctrl):
            with patch("labctl.power.base.PowerController.from_plug"):
                result = flash_image(
                    sbc_name="test-sbc-1",
                    image_path=f"{self.host_dir}/test.img",
                )

        assert "Error" in result
        assert "left on host" in result
        # Should NOT have called switch_to_dut
        mock_ctrl.switch_to_dut.assert_not_called()


# ---------------------------------------------------------------------------
# Boot Test Tool tests
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("allow_tmp_host_paths")
class TestMcpBootTest:
    """Tests for MCP boot_test tool."""

    def test_boot_test_sbc_not_found(self, mock_manager):
        from labctl.mcp_server import boot_test

        result = boot_test(sbc_name="nonexistent", expect_pattern="ok")
        assert "Error" in result
        assert "not found" in result

    def test_boot_test_no_console_port(self, mock_manager):
        """test-sbc-2 has no console port."""
        from labctl.mcp_server import boot_test

        result = boot_test(sbc_name="test-sbc-2", expect_pattern="ok")
        assert "Error" in result
        assert "console" in result.lower()

    def test_boot_test_no_power_plug(self, mock_manager):
        """SBC with console but no power plug."""
        from labctl.mcp_server import boot_test

        # Add console port to sbc-2 but it has no power plug
        sbc2 = mock_manager.get_sbc_by_name("test-sbc-2")
        mock_manager.assign_serial_port(
            sbc_id=sbc2.id,
            port_type=PortType.CONSOLE,
            device_path="/dev/lab/port-2",
            tcp_port=4001,
        )

        result = boot_test(sbc_name="test-sbc-2", expect_pattern="ok")
        assert "Error" in result
        assert "power" in result.lower()

    def test_boot_test_missing_dest(self, mock_manager):
        """Image specified without dest should error."""
        from labctl.mcp_server import boot_test

        result = boot_test(
            sbc_name="test-sbc-1",
            expect_pattern="ok",
            image=f"{self.host_dir}/test.bin",
        )
        assert "Error" in result
        assert "dest" in result.lower()

    def test_boot_test_success(self, mock_manager):
        """Test successful boot test run."""
        from labctl.mcp_server import boot_test
        from labctl.serial.boot_test import BootRunResult, BootTestResult

        mock_result = BootTestResult(
            sbc_name="test-sbc-1",
            expect_pattern="ok",
            total_runs=2,
            timeout_per_run=10.0,
            runs=[
                BootRunResult(1, True, 5.0, True),
                BootRunResult(2, True, 6.0, True),
            ],
        )

        with patch(
            "labctl.serial.boot_test.run_boot_test",
            return_value=mock_result,
        ):
            with patch("labctl.power.base.PowerController.from_plug"):
                result = boot_test(
                    sbc_name="test-sbc-1",
                    expect_pattern="ok",
                    runs=2,
                    timeout=10.0,
                )

        assert "2/2" in result
        assert "100%" in result

    def test_boot_test_runtime_error(self, mock_manager):
        """Test boot test handles runtime errors."""
        from labctl.mcp_server import boot_test

        with patch(
            "labctl.serial.boot_test.run_boot_test",
            side_effect=RuntimeError("power failure"),
        ):
            with patch("labctl.power.base.PowerController.from_plug"):
                result = boot_test(
                    sbc_name="test-sbc-1",
                    expect_pattern="ok",
                    runs=1,
                )

        assert "Error" in result
        assert "power failure" in result


# ---------------------------------------------------------------------------
# Remove / Unassign Tool tests
# ---------------------------------------------------------------------------


class TestMcpRemoveTools:
    """Tests for MCP remove and unassign tools."""

    def test_boot_test_cycles_through_pre_power_bindings(self, mock_manager):
        from labctl.mcp_server import boot_test
        from labctl.serial.boot_test import BootTestResult

        def fake_run(**kwargs):
            kwargs["power_cycle_fn"]()
            return BootTestResult(
                sbc_name="test-sbc-1",
                expect_pattern="ok",
                total_runs=1,
                timeout_per_run=1.0,
            )

        with (
            patch("labctl.serial.boot_test.run_boot_test", side_effect=fake_run),
            patch("labctl.power.base.PowerController.from_plug") as from_plug,
            patch("labctl.actuators.runtime.power_cycle_with_bindings") as cycle,
        ):
            boot_test(sbc_name="test-sbc-1", expect_pattern="ok", runs=1)

        manager, sbc, controller, delay = cycle.call_args.args
        assert (manager, sbc.name, controller, delay.seconds) == (
            mock_manager,
            "test-sbc-1",
            from_plug.return_value,
            3.0,
        )

    def test_boot_test_relays_checked_before_anything(self, mock_manager):
        from labctl.actuators.runtime import PrePowerCheckError
        from labctl.mcp_server import boot_test

        with (
            patch("labctl.serial.boot_test.run_boot_test") as run,
            patch(
                "labctl.actuators.runtime.check_power_on",
                side_effect=PrePowerCheckError("relay gone"),
            ),
        ):
            result = boot_test(sbc_name="test-sbc-1", expect_pattern="ok", runs=1)

        assert result == "Error: relay gone. Nothing changed."
        run.assert_not_called()

    def test_boot_test_relay_failure_is_an_error(self, mock_manager):
        from labctl.actuators.runtime import ActuationError
        from labctl.mcp_server import boot_test

        def fake_run(**kwargs):
            kwargs["power_cycle_fn"]()

        with (
            patch("labctl.serial.boot_test.run_boot_test", side_effect=fake_run),
            patch("labctl.power.base.PowerController.from_plug"),
            patch(
                "labctl.actuators.runtime.power_cycle_with_bindings",
                side_effect=ActuationError("relay gone"),
            ),
        ):
            result = boot_test(sbc_name="test-sbc-1", expect_pattern="ok", runs=1)

        assert result == "Error: relay gone"

    def test_remove_serial_port(self, mock_manager):
        from labctl.mcp_server import remove_serial_port

        result = remove_serial_port(sbc_name="test-sbc-1", port_type="console")
        assert "Removed" in result

    def test_remove_serial_port_not_found(self, mock_manager):
        from labctl.mcp_server import remove_serial_port

        result = remove_serial_port(sbc_name="nonexistent")
        assert "Error" in result

    def test_remove_serial_port_none_assigned(self, mock_manager):
        from labctl.mcp_server import remove_serial_port

        result = remove_serial_port(sbc_name="test-sbc-2", port_type="console")
        assert "No console port" in result

    def test_remove_network_address(self, mock_manager):
        from labctl.mcp_server import remove_network_address

        result = remove_network_address(sbc_name="test-sbc-1", address_type="ethernet")
        assert "Removed" in result

    def test_remove_network_address_not_found(self, mock_manager):
        from labctl.mcp_server import remove_network_address

        result = remove_network_address(sbc_name="nonexistent")
        assert "Error" in result

    def test_remove_power_plug(self, mock_manager):
        from labctl.mcp_server import remove_power_plug

        result = remove_power_plug(sbc_name="test-sbc-1")
        assert "Removed" in result

    def test_remove_power_plug_none(self, mock_manager):
        from labctl.mcp_server import remove_power_plug

        result = remove_power_plug(sbc_name="test-sbc-2")
        assert "No power plug" in result

    def test_sdwire_unassign(self, mock_manager):
        from labctl.mcp_server import sdwire_unassign

        result = sdwire_unassign(sbc_name="test-sbc-1")
        assert "Removed" in result

    def test_sdwire_unassign_none(self, mock_manager):
        from labctl.mcp_server import sdwire_unassign

        result = sdwire_unassign(sbc_name="test-sbc-2")
        assert "No SDWire" in result


# ---------------------------------------------------------------------------
# Serial/SDWire Device CRUD Tool tests
# ---------------------------------------------------------------------------


class TestMcpDeviceCrudTools:
    """Tests for MCP device creation and removal tools."""

    def test_add_serial_device(self, mock_manager):
        from labctl.mcp_server import add_serial_device

        result = add_serial_device(name="new-port", usb_path="1-10.2.1", vendor="FTDI")
        assert "Registered" in result
        assert "new-port" in result

    def test_add_serial_device_duplicate(self, mock_manager):
        from labctl.mcp_server import add_serial_device

        # port-1 already exists in populated_manager
        result = add_serial_device(name="port-1", usb_path="1-10.2.1")
        assert "Error" in result

    def test_remove_serial_device(self, mock_manager):
        from labctl.mcp_server import add_serial_device, remove_serial_device

        add_serial_device(name="temp-port", usb_path="1-99.1")
        result = remove_serial_device(name="temp-port")
        assert "Removed" in result

    def test_remove_serial_device_not_found(self, mock_manager):
        from labctl.mcp_server import remove_serial_device

        result = remove_serial_device(name="nonexistent")
        assert "Error" in result

    @pytest.fixture
    def discover(self):
        """The connected SDWire devices."""
        with patch(
            "labctl.sdwire.controller.discover_sdwire_devices",
            return_value=[
                {"serial_number": "serial-new-123", "device_type": "sdwirec"},
                {"serial_number": "serial-new-456", "device_type": "sdwirec"},
            ],
        ) as discover:
            yield discover

    def test_sdwire_add(self, mock_manager, discover):
        from labctl.mcp_server import sdwire_add

        result = sdwire_add(name="new-sdwire", serial_number="serial-new-123")
        assert "Registered" in result
        assert "new-sdwire" in result

    def test_sdwire_add_duplicate(self, mock_manager, discover):
        from labctl.mcp_server import sdwire_add

        # sdwire-1 already exists
        result = sdwire_add(name="sdwire-1", serial_number="serial-new-123")
        assert "Error" in result
        assert "No connected" not in result

    def test_sdwire_add_unknown_serial(self, mock_manager, discover):
        from labctl.mcp_server import sdwire_add

        result = sdwire_add(name="new-sdwire", serial_number="nope")
        assert result.startswith("Error: No connected SDWire device")
        assert "Connected: serial-new-123, serial-new-456." in result
        assert "force=true" in result
        assert mock_manager.get_sdwire_device_by_name("new-sdwire") is None

    @pytest.mark.parametrize(
        "device_type, extra", [("sdwirec", ""), ("sdwire", ", device_type='sdwire'")]
    )
    def test_sdwire_add_swapped(self, mock_manager, discover, device_type, extra):
        from labctl.mcp_server import sdwire_add

        result = sdwire_add(
            name="serial-new-123", serial_number="new-sdwire", device_type=device_type
        )
        assert result.startswith("Error:")
        assert result.endswith(
            "Did you mean: sdwire_add(name='new-sdwire', "
            f"serial_number='serial-new-123'{extra})"
        )
        assert mock_manager.get_sdwire_device_by_name("serial-new-123") is None

    def test_sdwire_add_discovery_unavailable(self, mock_manager, discover):
        from labctl.mcp_server import sdwire_add

        discover.side_effect = RuntimeError("no sdwire package")
        result = sdwire_add(name="new-sdwire", serial_number="serial-new-123")
        assert result.startswith("Error:")
        assert "discovery failed (no sdwire package)" in result
        assert "force=true" in result
        assert mock_manager.get_sdwire_device_by_name("new-sdwire") is None

    def test_sdwire_add_force(self, mock_manager, discover):
        from labctl.mcp_server import sdwire_add

        discover.side_effect = RuntimeError("no sdwire package")
        result = sdwire_add(name="new-sdwire", serial_number="nope", force=True)
        assert "Registered" in result
        discover.assert_not_called()

    def test_sdwire_remove(self, mock_manager):
        from labctl.mcp_server import sdwire_add, sdwire_remove

        sdwire_add(name="temp-sdwire", serial_number="temp-serial-999", force=True)
        result = sdwire_remove(name="temp-sdwire")
        assert "Removed" in result

    def test_sdwire_remove_not_found(self, mock_manager):
        from labctl.mcp_server import sdwire_remove

        result = sdwire_remove(name="nonexistent")
        assert "Error" in result

    def test_sdwire_assign(self, mock_manager):
        from labctl.mcp_server import sdwire_add, sdwire_assign

        sdwire_add(name="assign-sw", serial_number="assign-serial-123", force=True)
        result = sdwire_assign(sbc_name="test-sbc-2", device_name="assign-sw")
        assert "Assigned" in result

    def test_sdwire_assign_bad_sbc(self, mock_manager):
        from labctl.mcp_server import sdwire_assign

        result = sdwire_assign(sbc_name="nonexistent", device_name="sdwire-1")
        assert "Error" in result

    def test_sdwire_assign_bad_device(self, mock_manager):
        from labctl.mcp_server import sdwire_assign

        result = sdwire_assign(sbc_name="test-sbc-1", device_name="nonexistent")
        assert "Error" in result


# ---------------------------------------------------------------------------
# Discovery Tool tests
# ---------------------------------------------------------------------------


class TestMcpDiscoveryTools:
    """Tests for MCP hardware discovery tools."""

    def test_sdwire_discover_no_package(self, mock_manager):
        from labctl.mcp_server import sdwire_discover

        with patch(
            "labctl.sdwire.controller.discover_sdwire_devices",
            side_effect=RuntimeError("sdwire package not installed"),
        ):
            result = sdwire_discover()
        assert "Error" in result

    def test_sdwire_discover_empty(self, mock_manager):
        from labctl.mcp_server import sdwire_discover

        with patch(
            "labctl.sdwire.controller.discover_sdwire_devices",
            return_value=[],
        ):
            result = sdwire_discover()
        assert "No SDWire" in result

    def test_sdwire_discover_found(self, mock_manager):
        from labctl.mcp_server import sdwire_discover

        with patch(
            "labctl.sdwire.controller.discover_sdwire_devices",
            return_value=[{"serial_number": "abc", "device_type": "sdwirec"}],
        ):
            result = sdwire_discover()
        assert "abc" in result
        assert "sdwirec" in result

    def test_serial_discover_empty(self, mock_manager):
        from labctl.mcp_server import serial_discover

        with patch("labctl.serial.udev.discover_usb_serial", return_value=[]):
            result = serial_discover()
        assert "No USB-serial" in result

    def test_serial_discover_found(self, mock_manager):
        from labctl.mcp_server import serial_discover

        with patch(
            "labctl.serial.udev.discover_usb_serial",
            return_value=[{"device": "/dev/ttyUSB0", "usb_path": "1-10.1"}],
        ):
            result = serial_discover()
        assert "ttyUSB0" in result

    def test_recent_activity_resource(self, mock_manager, populated_manager):
        from labctl.mcp_server import get_recent_activity_resource

        with audit.activity_context("cli:alice", "cli"):
            populated_manager.create_sbc(name="activity-mcp-sbc", project="proj")

        result = json.loads(get_recent_activity_resource())
        assert any(
            evt["entity_name"] == "activity-mcp-sbc" and evt["actor"] == "cli:alice"
            for evt in result
        )

    def test_activity_for_sbc_resource(self, mock_manager, populated_manager):
        from labctl.mcp_server import get_activity_for_sbc_resource

        with audit.activity_context("cli:alice", "cli"):
            populated_manager.create_sbc(name="activity-filter-a", project="proj")
            populated_manager.create_sbc(name="activity-filter-b", project="proj")

        result = json.loads(get_activity_for_sbc_resource("activity-filter-a"))
        assert result
        assert all(evt["entity_name"] == "activity-filter-a" for evt in result)


# ---------------------------------------------------------------------------
# Claim Tool + Resource tests
# ---------------------------------------------------------------------------


@pytest.fixture
def claims_env(populated_manager, tmp_path):
    """Patch _get_manager, _get_config, and session identity for claim tests."""
    from labctl.core.config import ClaimsConfig, Config

    config = Config()
    config.claims = ClaimsConfig(
        enabled=True,
        default_duration_minutes=30,
        max_duration_minutes=60,
        min_duration_minutes=1,
        grace_period_seconds=60,
    )
    config.database_path = tmp_path / "test.db"

    with (
        patch("labctl.mcp_server._get_manager", return_value=populated_manager),
        patch("labctl.mcp_server._get_config", return_value=config),
        patch("labctl.mcp_server._SESSION_ID", "test-session-1"),
        patch("labctl.mcp_server._SESSION_KIND", "mcp-stdio"),
        patch("labctl.mcp_server._AGENT_NAME", "test-agent"),
    ):
        yield populated_manager


class TestMcpClaimTools:
    """Tests for MCP claim_sbc, release_sbc, renew_sbc_claim, etc."""

    def test_claim_and_release_round_trip(self, claims_env):
        from labctl.mcp_server import claim_sbc, list_claims, release_sbc

        result = json.loads(
            claim_sbc(sbc_name="test-sbc-1", reason="bringup", duration_minutes=10)
        )
        assert result["status"] == "claimed"
        assert result["claim"]["agent_name"] == "test-agent"

        claims = json.loads(list_claims())
        assert len(claims["active_claims"]) == 1

        result = json.loads(release_sbc(sbc_name="test-sbc-1"))
        assert result["status"] == "released"

        claims = json.loads(list_claims())
        assert len(claims["active_claims"]) == 0

    def test_claim_conflict(self, claims_env):
        from labctl.mcp_server import claim_sbc

        # Claim by a different session first
        claims_env.claim_sbc(
            sbc_name="test-sbc-1",
            agent_name="other",
            session_id="other-session",
            session_kind="cli",
            duration_seconds=600,
            reason="first",
        )

        result = json.loads(claim_sbc(sbc_name="test-sbc-1", reason="second"))
        assert result["error"] == "sbc_claimed"
        assert "hints" in result

    def test_claim_unknown_sbc(self, claims_env):
        from labctl.mcp_server import claim_sbc

        result = json.loads(claim_sbc(sbc_name="ghost", reason="r"))
        assert result["error"] == "unknown_sbc"

    def test_claim_duration_out_of_bounds(self, claims_env):
        from labctl.mcp_server import claim_sbc

        result = json.loads(
            claim_sbc(sbc_name="test-sbc-1", reason="r", duration_minutes=120)
        )
        assert result["error"] == "duration_out_of_bounds"

    def test_renew_extends_claim(self, claims_env):
        from labctl.mcp_server import claim_sbc, renew_sbc_claim

        claim_sbc(sbc_name="test-sbc-1", reason="r", duration_minutes=10)
        result = json.loads(renew_sbc_claim(sbc_name="test-sbc-1", duration_minutes=20))
        assert result["status"] == "renewed"
        assert result["claim"]["duration_seconds"] == 1200

    def test_renew_non_claimant(self, claims_env):
        from labctl.mcp_server import renew_sbc_claim

        claims_env.claim_sbc(
            sbc_name="test-sbc-1",
            agent_name="other",
            session_id="other-session",
            session_kind="cli",
            duration_seconds=600,
            reason="holding",
        )
        result = json.loads(renew_sbc_claim(sbc_name="test-sbc-1"))
        assert result["error"] == "not_claimant"

    def test_release_non_claimant(self, claims_env):
        from labctl.mcp_server import release_sbc

        claims_env.claim_sbc(
            sbc_name="test-sbc-1",
            agent_name="other",
            session_id="other-session",
            session_kind="cli",
            duration_seconds=600,
            reason="holding",
        )
        result = json.loads(release_sbc(sbc_name="test-sbc-1"))
        assert result["error"] == "not_claimant"

    def test_get_claim_when_free(self, claims_env):
        from labctl.mcp_server import get_claim

        result = json.loads(get_claim(sbc_name="test-sbc-1"))
        assert result["claimed"] is False

    def test_get_claim_when_held(self, claims_env):
        from labctl.mcp_server import claim_sbc, get_claim

        claim_sbc(sbc_name="test-sbc-1", reason="r")
        result = json.loads(get_claim(sbc_name="test-sbc-1"))
        assert result["claimed"] is True
        assert result["claim"]["agent_name"] == "test-agent"

    def test_request_release_recorded(self, claims_env):
        from labctl.mcp_server import (
            claim_sbc,
            get_claim,
            request_sbc_release,
        )

        claim_sbc(sbc_name="test-sbc-1", reason="r")
        result = json.loads(
            request_sbc_release(sbc_name="test-sbc-1", reason="need it")
        )
        assert result["status"] == "request_recorded"

        claim = json.loads(get_claim(sbc_name="test-sbc-1"))
        assert len(claim["claim"]["pending_requests"]) == 1

    def test_force_release(self, claims_env):
        from labctl.mcp_server import force_release_sbc

        claims_env.claim_sbc(
            sbc_name="test-sbc-1",
            agent_name="other",
            session_id="other-session",
            session_kind="cli",
            duration_seconds=600,
            reason="holding",
        )
        result = json.loads(
            force_release_sbc(sbc_name="test-sbc-1", reason="emergency")
        )
        assert result["status"] == "force_released"
        assert result["was_held_by"] == "other"


class TestMcpClaimDefaultsAndNames:
    """claim_sbc's duration default comes from claims.default_duration_minutes,
    and claims.require_agent_name refuses unnamed claims."""

    def test_default_duration_from_config(self, claims_env):
        from labctl import mcp_server

        mcp_server._get_config().claims.default_duration_minutes = 45
        result = json.loads(mcp_server.claim_sbc(sbc_name="test-sbc-1", reason="r"))
        assert result["status"] == "claimed"
        assert result["claim"]["duration_seconds"] == 45 * 60

    def test_unnamed_refused_when_required(self, claims_env):
        from labctl import mcp_server

        mcp_server._get_config().claims.require_agent_name = True
        with patch("labctl.mcp_server._AGENT_NAME", None):
            result = json.loads(
                mcp_server.claim_sbc(sbc_name="test-sbc-1", agent_name="  ")
            )
        assert result["error"] == "agent_name_required"
        assert claims_env.get_active_claim("test-sbc-1") is None

    def test_named_in_call_allowed_and_kept(self, claims_env):
        from labctl import mcp_server

        mcp_server._get_config().claims.require_agent_name = True
        with patch("labctl.mcp_server._AGENT_NAME", None):
            result = json.loads(
                mcp_server.claim_sbc(sbc_name="test-sbc-1", agent_name=" fw-bot ")
            )
            assert result["claim"]["agent_name"] == "fw-bot"
            # The name set earlier in the session counts for later claims.
            result = json.loads(mcp_server.claim_sbc(sbc_name="test-sbc-2"))
        assert result["status"] == "claimed"
        assert result["claim"]["agent_name"] == "fw-bot"

    def test_authenticated_user_counts_as_name(self, claims_env):
        from labctl import mcp_server

        mcp_server._get_config().claims.require_agent_name = True
        with (
            patch("labctl.mcp_server._AGENT_NAME", None),
            patch.dict(mcp_server._USER_AGENT_NAMES, clear=True),
            patch("labctl.mcp_server._authenticated_user", return_value="alice"),
        ):
            result = json.loads(mcp_server.claim_sbc(sbc_name="test-sbc-1"))
        assert result["status"] == "claimed"
        assert result["claim"]["agent_name"] == "alice"

    def test_unauthenticated_http_name_not_shared(self, claims_env):
        """Over unauthenticated HTTP one client's agent_name must not name
        (or count as the name of) another client's claim."""
        from labctl import mcp_server

        mcp_server._get_config().claims.require_agent_name = True
        with (
            patch("labctl.mcp_server._AGENT_NAME", None),
            patch("labctl.mcp_server._SESSION_KIND", "mcp-http"),
            patch("labctl.mcp_server._authenticated_user", return_value=None),
        ):
            first = json.loads(
                mcp_server.claim_sbc(sbc_name="test-sbc-1", agent_name="client-a")
            )
            assert first["claim"]["agent_name"] == "client-a"
            assert mcp_server._AGENT_NAME is None  # not remembered
            second = json.loads(mcp_server.claim_sbc(sbc_name="test-sbc-2"))
            assert second["error"] == "agent_name_required"
            assert mcp_server._get_agent_name().startswith("unnamed-")

    def test_unauthenticated_http_unnamed_claim_not_named_by_others(self, claims_env):
        from labctl import mcp_server

        with (
            patch("labctl.mcp_server._AGENT_NAME", None),
            patch("labctl.mcp_server._SESSION_KIND", "mcp-http"),
            patch("labctl.mcp_server._authenticated_user", return_value=None),
        ):
            mcp_server.claim_sbc(sbc_name="test-sbc-1", agent_name="client-a")
            result = json.loads(mcp_server.claim_sbc(sbc_name="test-sbc-2"))
        assert result["claim"]["agent_name"].startswith("unnamed-")

    def test_stdio_name_remembered(self, claims_env):
        from labctl import mcp_server

        with (
            patch("labctl.mcp_server._AGENT_NAME", None),
            patch("labctl.mcp_server._SESSION_KIND", "mcp-stdio"),
        ):
            mcp_server.claim_sbc(sbc_name="test-sbc-1", agent_name="solo")
            assert mcp_server._get_agent_name() == "solo"

    def test_unnamed_allowed_by_default(self, claims_env):
        from labctl import mcp_server

        with patch("labctl.mcp_server._AGENT_NAME", None):
            result = json.loads(mcp_server.claim_sbc(sbc_name="test-sbc-1"))
        assert result["status"] == "claimed"
        assert result["claim"]["agent_name"].startswith("unnamed-")


class TestMcpClaimResources:
    """Tests for claim MCP resources."""

    def test_list_claims_resource_empty(self, claims_env):
        from labctl.mcp_server import list_claims_resource

        result = json.loads(list_claims_resource())
        assert result == []

    def test_list_claims_resource_with_claim(self, claims_env):
        from labctl.mcp_server import claim_sbc, list_claims_resource

        claim_sbc(sbc_name="test-sbc-1", reason="r")
        result = json.loads(list_claims_resource())
        assert len(result) == 1
        assert result[0]["sbc_name"] == "test-sbc-1"

    def test_get_claim_resource(self, claims_env):
        from labctl.mcp_server import claim_sbc, get_claim_resource

        claim_sbc(sbc_name="test-sbc-1", reason="r")
        result = json.loads(get_claim_resource("test-sbc-1"))
        assert result["claimed"] is True

    def test_claim_history_resource(self, claims_env):
        from labctl.mcp_server import (
            claim_sbc,
            get_claim_history_resource,
            release_sbc,
        )

        claim_sbc(sbc_name="test-sbc-1", reason="first run")
        release_sbc(sbc_name="test-sbc-1")
        result = json.loads(get_claim_history_resource("test-sbc-1"))
        assert len(result) == 1
        assert result[0]["agent_name"] == "test-agent"


class TestMcpClaimEnforcement:
    """Tests that mutating ops are gated by other-agent claims."""

    def test_power_on_blocked_by_other_claim(self, claims_env):
        from labctl.mcp_server import power_on

        claims_env.claim_sbc(
            sbc_name="test-sbc-1",
            agent_name="other",
            session_id="other-session",
            session_kind="cli",
            duration_seconds=600,
            reason="holding",
        )
        result = power_on(sbc_name="test-sbc-1")
        data = json.loads(result)
        assert data["error"] == "sbc_claimed"
        assert "other" in data["claim"]["agent_name"]

    def test_power_on_allowed_for_claimant(self, claims_env):
        from labctl.mcp_server import claim_sbc, power_on

        claim_sbc(sbc_name="test-sbc-1", reason="my claim")

        # power_on will try actual power control — mock it
        with patch("labctl.power.base.PowerController.from_plug") as m:
            m.return_value.power_on.return_value = True
            result = power_on(sbc_name="test-sbc-1")
        assert "Power ON" in result

    def test_authenticated_users_are_separate_claimants(self, claims_env):
        """Over authenticated HTTP, alice's claim blocks bob's mutating
        calls, bob can't release it, and each user has an agent name."""
        from labctl.mcp_server import claim_sbc, power_on, release_sbc

        with patch("labctl.mcp_server._authenticated_user", return_value="alice"):
            claimed = json.loads(claim_sbc(sbc_name="test-sbc-1", reason="mine"))
        assert claimed["status"] == "claimed"
        active = claims_env.get_active_claim("test-sbc-1")
        assert active.session_id == "test-session-1:alice"
        assert claimed["claim"]["agent_name"] == "alice"

        with (
            patch("labctl.mcp_server._authenticated_user", return_value="bob"),
            patch("labctl.power.base.PowerController.from_plug") as power,
        ):
            blocked = json.loads(power_on(sbc_name="test-sbc-1"))
            not_released = json.loads(release_sbc(sbc_name="test-sbc-1"))
        assert blocked["error"] == "sbc_claimed"
        power.assert_not_called()
        assert not_released.get("status") != "released"

        with (
            patch("labctl.mcp_server._authenticated_user", return_value="alice"),
            patch("labctl.power.base.PowerController.from_plug") as power,
        ):
            power.return_value.power_on.return_value = True
            assert "Power ON" in power_on(sbc_name="test-sbc-1")

    def test_agent_name_is_per_user(self, claims_env):
        from labctl import mcp_server

        with patch.dict(mcp_server._USER_AGENT_NAMES, clear=True):
            with patch.object(mcp_server, "_authenticated_user", return_value="alice"):
                mcp_server._set_agent_name("alice-bot")
                assert mcp_server._get_agent_name() == "alice-bot"
            with patch.object(mcp_server, "_authenticated_user", return_value="bob"):
                assert mcp_server._get_agent_name() == "bob"
            assert mcp_server._get_agent_name() == "test-agent"

    def test_power_on_allowed_when_unclaimed(self, claims_env):
        from labctl.mcp_server import power_on

        with patch("labctl.power.base.PowerController.from_plug") as m:
            m.return_value.power_on.return_value = True
            result = power_on(sbc_name="test-sbc-1")
        assert "Power ON" in result

    def test_remove_sbc_blocked_by_claim(self, claims_env):
        from labctl.mcp_server import remove_sbc

        claims_env.claim_sbc(
            sbc_name="test-sbc-1",
            agent_name="other",
            session_id="other-session",
            session_kind="cli",
            duration_seconds=600,
            reason="holding",
        )
        result = remove_sbc(name="test-sbc-1")
        data = json.loads(result)
        assert data["error"] == "sbc_claimed"


class TestMcpAtexitAndSweep:
    """Tests for atexit claim release and background sweep."""

    def test_release_session_claims(self, claims_env):
        """_release_session_claims releases this session's claims."""
        from labctl.mcp_server import _release_session_claims, claim_sbc

        claim_sbc(sbc_name="test-sbc-1", reason="will exit")
        assert claims_env.get_active_claim("test-sbc-1") is not None

        _release_session_claims()
        assert claims_env.get_active_claim("test-sbc-1") is None

    def test_release_session_claims_ignores_other_sessions(self, claims_env):
        """_release_session_claims doesn't touch other sessions' claims."""
        from labctl.mcp_server import _release_session_claims

        claims_env.claim_sbc(
            sbc_name="test-sbc-1",
            agent_name="other",
            session_id="other-session",
            session_kind="cli",
            duration_seconds=600,
            reason="not mine",
        )
        _release_session_claims()
        assert claims_env.get_active_claim("test-sbc-1") is not None

    def test_release_session_claims_includes_http_users(self, claims_env):
        """Per-user claims of this process go too; a session ID that merely
        starts with ours (another process) is left alone."""
        from labctl.mcp_server import _release_session_claims, claim_sbc

        with patch("labctl.mcp_server._authenticated_user", return_value="alice"):
            claim_sbc(sbc_name="test-sbc-1", reason="alice")
        claims_env.claim_sbc(
            sbc_name="test-sbc-2",
            agent_name="other",
            session_id="test-session-10",
            session_kind="mcp-stdio",
            duration_seconds=600,
            reason="other process",
        )
        _release_session_claims()
        assert claims_env.get_active_claim("test-sbc-1") is None
        assert claims_env.get_active_claim("test-sbc-2") is not None

    def test_exit_ends_claims_as_session_lost_without_statement(self, claims_env):
        """The holder never released it: session-lost, no statement, as the
        dead-session sweep ends a dead process's claim (#84 §2)."""
        from labctl.core.models import ReleaseReason
        from labctl.mcp_server import _release_session_claims, claim_sbc

        claim_sbc(sbc_name="test-sbc-1", reason="will exit", hold="session")
        _release_session_claims()
        [ended] = claims_env.list_claim_history("test-sbc-1")
        assert ended.release_reason == ReleaseReason.SESSION_LOST
        assert ended.has_statement is False
        assert ended.statement_dict() is None
        assert ended.released_by == "system"
        assert ended.lapsed

    def test_next_claimant_custody_says_state_unknown(self, claims_env):
        from labctl.mcp_server import _release_session_claims, claim_sbc

        claim_sbc(sbc_name="test-sbc-1", reason="will exit", hold="session")
        _release_session_claims()
        with patch("labctl.mcp_server._SESSION_ID", "mcp-stdio:next"):
            nxt = json.loads(claim_sbc(sbc_name="test-sbc-1", reason="next"))
        custody = nxt["custody"]
        [holder] = custody["holders_since"]
        assert holder["custody_id"] == "test-session-1"
        assert holder["statement"] is None
        assert holder["ended"] == "session-lost"
        assert holder["note"] == (
            "ended without a statement (session-lost); state unknown"
        )
        assert custody["warning"] == (
            "last holder test-agent ended without a statement "
            "(session-lost); state unknown"
        )

    def test_exit_end_is_recorded_as_session_lost_by_daemon_mcp(self, claims_env):
        from labctl.mcp_server import _release_session_claims, claim_sbc

        claim_sbc(sbc_name="test-sbc-1", reason="will exit")
        _release_session_claims()
        rows = claims_env.db.execute(
            "SELECT action, actor, source FROM audit_log"
            " WHERE action IN ('release', 'session_lost')"
        )
        assert [(r["action"], r["actor"], r["source"]) for r in rows] == [
            ("session_lost", "daemon:mcp", "daemon")
        ]

    def test_exit_end_counts_as_session_lost_in_metrics(self, claims_env):
        from labctl.mcp_server import _release_session_claims, claim_sbc

        claim_sbc(sbc_name="test-sbc-1", reason="will exit")
        _release_session_claims()
        metrics = claims_env.get_claim_metrics()
        assert metrics["session_lost"] == 1
        assert metrics["released"] == 0

    def test_exit_leaves_a_claim_past_its_deadline_to_the_sweep(self, claims_env):
        """A claim already past its deadline expired: the sweep records it
        as expired, not as session-lost."""
        from labctl.core import timeutil
        from labctl.core.models import ReleaseReason
        from labctl.mcp_server import _release_session_claims, claim_sbc

        claim_sbc(sbc_name="test-sbc-1", reason="ran out")
        claims_env.db.execute_modify(
            "UPDATE claims SET expires_at = ?",
            (timeutil.to_db(timeutil.now() - timedelta(minutes=1)),),
        )
        _release_session_claims()
        claims_env.expire_stale_claims(grace_seconds=0)
        [ended] = claims_env.list_claim_history("test-sbc-1")
        assert ended.release_reason == ReleaseReason.EXPIRED

    def test_exit_end_lapse_notice_for_the_users_next_session(self, claims_env):
        """Over HTTP the user's claims count as theirs from any session
        (D015): after a restart, the user's next session is told the claim
        ended with the old session (a lapse), not that they released it."""
        from labctl import mcp_server
        from labctl.mcp_server import _claim_notices, _release_session_claims

        mcp_server._REPORTED_LAPSES.clear()
        with (
            patch("labctl.mcp_server._SESSION_KIND", "mcp-http"),
            patch("labctl.mcp_server._SESSION_ID", "mcp-http:1-1"),
            patch("labctl.mcp_server._authenticated_user", return_value="alice"),
        ):
            mcp_server.claim_sbc(sbc_name="test-sbc-1", reason="alice")
            _release_session_claims()
        with (
            patch("labctl.mcp_server._SESSION_KIND", "mcp-http"),
            patch("labctl.mcp_server._SESSION_ID", "mcp-http:2-2"),
            patch("labctl.mcp_server._authenticated_user", return_value="alice"),
        ):
            notices = _claim_notices(["test-sbc-1"])
            elsewhere = _claim_notices([])
        entry = notices["claim_status"]["test-sbc-1"]
        assert entry["held"] is False and entry["lapsed"] is True
        assert "because its session ended" in entry["warning"]
        assert "no longer protected" in entry["warning"]
        assert notices["claim_warnings"] == [entry["warning"]]
        assert elsewhere == {}  # reported once outside its board
        mcp_server._REPORTED_LAPSES.clear()

    def test_exit_with_database_gone_is_silent(self):
        from labctl import mcp_server

        with patch.object(mcp_server, "_get_manager", side_effect=RuntimeError("x")):
            mcp_server._release_session_claims()  # must not raise

    def test_exit_restores_audit_context(self, claims_env):
        from labctl.core import audit
        from labctl.mcp_server import _release_session_claims, claim_sbc

        claim_sbc(sbc_name="test-sbc-1", reason="will exit")
        _release_session_claims()
        assert audit.current_actor() == "internal"

    def test_exit_end_no_lapse_notice_for_next_stdio_session(self, claims_env):
        """A new stdio process is a new identity (no owner): it is not told
        about the old process's claims."""
        from labctl import mcp_server
        from labctl.mcp_server import _claim_notices, _release_session_claims

        mcp_server._REPORTED_LAPSES.clear()
        with patch("labctl.mcp_server._SESSION_ID", "mcp-stdio:1-1"):
            mcp_server.claim_sbc(sbc_name="test-sbc-1", reason="old", hold="session")
            _release_session_claims()
        with patch("labctl.mcp_server._SESSION_ID", "mcp-stdio:2-2"):
            assert _claim_notices(["test-sbc-1"]) == {}
            assert _claim_notices([]) == {}
        [ended] = claims_env.list_claim_history("test-sbc-1")
        assert ended.release_reason.value == "session-lost"
        mcp_server._REPORTED_LAPSES.clear()

    def test_exit_end_no_lapse_notice_for_other_users(self, claims_env):
        from labctl import mcp_server
        from labctl.mcp_server import _claim_notices, _release_session_claims

        mcp_server._REPORTED_LAPSES.clear()
        with (
            patch("labctl.mcp_server._SESSION_ID", "mcp-http:1-1"),
            patch("labctl.mcp_server._authenticated_user", return_value="alice"),
        ):
            mcp_server.claim_sbc(sbc_name="test-sbc-1", reason="alice")
            _release_session_claims()
        with (
            patch("labctl.mcp_server._SESSION_ID", "mcp-http:2-2"),
            patch("labctl.mcp_server._authenticated_user", return_value="bob"),
        ):
            assert _claim_notices(["test-sbc-1"]) == {}
        mcp_server._REPORTED_LAPSES.clear()


class TestMcpClaimMetricsResource:
    """Tests for lab://claims/metrics MCP resource."""

    def test_metrics_resource_empty(self, claims_env):
        from labctl.mcp_server import get_claim_metrics_resource

        result = json.loads(get_claim_metrics_resource())
        assert result["total"] == 0
        assert result["active"] == 0

    def test_metrics_resource_after_activity(self, claims_env):
        from labctl.mcp_server import (
            claim_sbc,
            get_claim_metrics_resource,
            release_sbc,
        )

        claim_sbc(sbc_name="test-sbc-1", reason="metrics test")
        release_sbc(sbc_name="test-sbc-1")
        result = json.loads(get_claim_metrics_resource())
        assert result["total"] == 1
        assert result["released"] == 1
        assert result["avg_duration_seconds"] is not None


class TestMcpClaimAdvisory:
    """Tests that pending release requests surface in tool responses."""

    def test_advisory_appended_on_claimant_success(self, claims_env):
        from labctl.mcp_server import claim_sbc

        # Claim as our session, then have someone request release
        claim_sbc(sbc_name="test-sbc-1", reason="my claim")
        claims_env.record_release_request(
            "test-sbc-1",
            requested_by="other-agent",
            reason="need the bench",
        )

        # power_on by claimant should include advisory
        from labctl.mcp_server import power_on

        with patch("labctl.power.base.PowerController.from_plug") as m:
            m.return_value.power_on.return_value = True
            result = power_on(sbc_name="test-sbc-1")

        assert "Power ON" in result
        assert "[claim advisory]" in result
        assert "other-agent" in result
        assert "need the bench" in result

    def test_no_advisory_when_no_requests(self, claims_env):
        from labctl.mcp_server import claim_sbc, power_on

        claim_sbc(sbc_name="test-sbc-1", reason="my claim")
        with patch("labctl.power.base.PowerController.from_plug") as m:
            m.return_value.power_on.return_value = True
            result = power_on(sbc_name="test-sbc-1")

        assert "Power ON" in result
        assert "[claim advisory]" not in result


# ---------------------------------------------------------------------------
# Actuator MCP tools (Phase 7)
# ---------------------------------------------------------------------------


@pytest.fixture
def actuator_lab(populated_manager, tmp_path, monkeypatch):
    """Manager with an actuator + recovery_mode binding ready to drive."""
    from labctl.actuators import runtime
    from labctl.actuators.mock import MockRelayDriver
    from labctl.core.models import (
        ChannelState,
        DriverName,
        SamplePhase,
        ShapeMode,
    )

    runtime._clear_runtime_state()

    actuator = populated_manager.create_actuator(
        "relay-1",
        DriverName.LCUS1_SERIAL,
        device_path="/dev/ttyUSB-relay-1",
    )
    populated_manager.add_actuator_channel(
        actuator.id, 1, default_state=ChannelState.OPEN
    )
    sbc = populated_manager.get_sbc_by_name("test-sbc-1")
    populated_manager.create_binding(
        sbc.id,
        "recovery_mode",
        populated_manager.get_actuator_channel(actuator.id, 1).id,
        shape_mode=ShapeMode.LATCH,
        shape_active=ChannelState.CLOSED,
        sample_phase=SamplePhase.PRE_POWER,
    )

    mock_driver = MockRelayDriver(channel_count=1)
    # The runtime layer and the mcp_server admin tools both look up
    # get_driver via `from labctl.actuators import get_driver`, so we
    # patch both the runtime alias and the package attribute.
    monkeypatch.setattr(
        "labctl.actuators.runtime.get_driver",
        lambda *a, **kw: mock_driver,
    )
    monkeypatch.setattr(
        "labctl.actuators.get_driver",
        lambda *a, **kw: mock_driver,
    )
    monkeypatch.setattr("labctl.mcp_server._get_manager", lambda: populated_manager)

    yield {
        "manager": populated_manager,
        "sbc": sbc,
        "actuator": actuator,
        "driver": mock_driver,
    }
    runtime._clear_runtime_state()


class TestMcpActuatorReadTools:
    def test_actuator_list(self, actuator_lab):
        from labctl.mcp_server import actuator_list

        result = actuator_list()
        data = json.loads(result)
        assert any(a["name"] == "relay-1" for a in data)

    def test_actuator_probe_records_result(self, actuator_lab):
        from labctl.mcp_server import actuator_probe

        result = actuator_probe(name="relay-1")
        data = json.loads(result)
        assert data["actuator"] == "relay-1"
        assert data["result"] == "ok"

        fresh = actuator_lab["manager"].get_actuator_by_name("relay-1")
        assert fresh.last_probe_result == "ok"

    def test_actuator_probe_unknown_actuator(self, actuator_lab):
        from labctl.mcp_server import actuator_probe

        result = actuator_probe(name="ghost")
        assert "not found" in result

    def test_bindings_list_filter(self, actuator_lab):
        from labctl.mcp_server import bindings_list

        all_b = json.loads(bindings_list())
        only = json.loads(bindings_list(sbc_name="test-sbc-1"))
        assert len(all_b) >= 1
        assert {b["sbc_name"] for b in only} == {"test-sbc-1"}


@pytest.fixture
def admin_actuator_ops_enabled(monkeypatch):
    """Enable the privileged actuator_* MCP tools for tests that need them."""

    def _config():
        # Build a minimally-populated config with admin ops enabled.
        from labctl.core.config import load_config

        cfg = load_config(None)
        cfg.mcp.allow_admin_actuator_ops = True
        return cfg

    monkeypatch.setattr("labctl.mcp_server._get_config", _config)
    return True


class TestMcpActuatorAdminTools:
    def test_actuator_add_creates_with_channels(
        self, mock_manager, admin_actuator_ops_enabled
    ):
        from labctl.mcp_server import actuator_add

        result = actuator_add(
            name="relay-new",
            driver="lcus1_serial",
            device_path="/dev/ttyUSB-x",
            channels=2,
        )
        assert "Added actuator" in result
        a = mock_manager.get_actuator_by_name("relay-new")
        assert len(a.channels) == 2

    def test_actuator_add_unimplemented_driver(
        self, mock_manager, admin_actuator_ops_enabled
    ):
        from labctl.mcp_server import actuator_add

        result = actuator_add(name="x", driver="numato_acm")
        assert "Error" in result
        assert "not implemented" in result.lower()

    def test_actuator_remove(self, actuator_lab, admin_actuator_ops_enabled):
        from labctl.mcp_server import actuator_remove

        result = actuator_remove(name="relay-1")
        assert "Removed actuator" in result
        assert actuator_lab["manager"].get_actuator_by_name("relay-1") is None

    def test_actuator_set_drives_and_persists(
        self, actuator_lab, admin_actuator_ops_enabled
    ):
        from labctl.mcp_server import actuator_set

        result = actuator_set(name="relay-1", channel=1, state="closed")
        assert "Set" in result
        assert actuator_lab["driver"].write_log[-1][1] is True

        ch = actuator_lab["manager"].get_actuator_channel(
            actuator_lab["actuator"].id, 1
        )
        assert ch.last_state.value == "closed"

    def test_actuator_set_open_failure_is_an_error_string(
        self, actuator_lab, admin_actuator_ops_enabled, monkeypatch
    ):
        from labctl.actuators.base import DriverError
        from labctl.mcp_server import actuator_set

        def refuse(transport):
            raise DriverError("permission denied opening /dev/x: join dialout")

        monkeypatch.setattr(actuator_lab["driver"], "open", refuse)
        result = actuator_set(name="relay-1", channel=1, state="closed")
        assert result == "Error: permission denied opening /dev/x: join dialout"
        assert actuator_lab["driver"].write_log == []

    def test_actuator_set_write_raising_is_recorded(
        self, actuator_lab, admin_actuator_ops_enabled, monkeypatch
    ):
        """The driver opened, then the write raised: the relay may have
        moved, so the raw set is recorded as an error (custody counts it)."""
        from labctl.actuators.base import DriverError
        from labctl.mcp_server import actuator_set

        def fail(index, *, closed):
            raise DriverError("serial write failed")

        monkeypatch.setattr(actuator_lab["driver"], "set_channel", fail)
        result = actuator_set(name="relay-1", channel=1, state="closed")
        assert result == "Error: serial write failed"
        rows = actuator_lab["manager"].db.execute(
            "SELECT result FROM audit_log WHERE action = 'actuator_set'"
            " AND entity_type = 'actuator_channel'"
        )
        assert [r["result"] for r in rows] == ["error"]


class TestMcpAdminGate:
    """Privileged actuator_* tools refuse without the config flag."""

    def test_actuator_add_disabled_by_default(self, mock_manager):
        from labctl.mcp_server import actuator_add

        result = actuator_add(
            name="relay-x",
            driver="lcus1_serial",
            device_path="/dev/ttyUSB-x",
            channels=1,
        )
        assert "disabled" in result.lower()
        assert mock_manager.get_actuator_by_name("relay-x") is None

    def test_actuator_remove_disabled_by_default(self, actuator_lab):
        from labctl.mcp_server import actuator_remove

        result = actuator_remove(name="relay-1")
        assert "disabled" in result.lower()
        # Actuator must still be there.
        assert actuator_lab["manager"].get_actuator_by_name("relay-1") is not None

    def test_actuator_set_disabled_by_default(self, actuator_lab):
        from labctl.mcp_server import actuator_set

        result = actuator_set(name="relay-1", channel=1, state="closed")
        assert "disabled" in result.lower()
        # No driver write happened.
        assert actuator_lab["driver"].write_log == []


class TestMcpDevicePathValidation:
    @pytest.mark.parametrize(
        "path,allowed",
        [
            ("/dev/lab/relay-rack1-a", True),
            ("/dev/serial/by-id/usb-FTDI_FT232R_AB12-if00-port0", True),
            ("/dev/ttyUSB0", True),
            ("/dev/ttyACM3", True),
            ("/etc/passwd", False),
            ("/dev/disk/by-id/usb-Whatever", False),
            ("/proc/self/mem", False),
            ("relative/path", False),
            # Path-traversal: '..' segment collapses past the allowed prefix.
            ("/dev/lab/../etc/passwd", False),
            ("/dev/serial/by-id/../../etc/shadow", False),
            # Single-component '..' suffix that normpath wouldn't collapse —
            # caught by the explicit '..' substring check.
            ("/dev/ttyUSB../disk/foo", False),
        ],
    )
    def test_path_allow_list(
        self, mock_manager, admin_actuator_ops_enabled, path, allowed
    ):
        from labctl.mcp_server import actuator_add

        result = actuator_add(
            name=f"relay-pv-{abs(hash(path)) % 10000}",
            driver="lcus1_serial",
            device_path=path,
            channels=1,
        )
        if allowed:
            assert "Added actuator" in result, result
        else:
            # Either the prefix check or the traversal check rejected it.
            assert (
                "not under any of the allowed prefixes" in result
                or "path traversal not allowed" in result
            ), result

    def test_traversal_rejected_with_explicit_message(
        self, mock_manager, admin_actuator_ops_enabled
    ):
        """The '..' check fires before the allow-list, with a distinct
        error so operators understand the rejection cause."""
        from labctl.mcp_server import actuator_add

        result = actuator_add(
            name="relay-traversal",
            driver="lcus1_serial",
            device_path="/dev/lab/../etc/passwd",
            channels=1,
        )
        assert "path traversal not allowed" in result
        assert mock_manager.get_actuator_by_name("relay-traversal") is None

    def test_empty_path_is_allowed(self, mock_manager, admin_actuator_ops_enabled):
        from labctl.mcp_server import actuator_add

        # device_path is optional — driver may discover via vid/pid/serial.
        result = actuator_add(name="relay-no-path", driver="lcus1_serial", channels=1)
        assert "Added actuator" in result


class TestMcpBindingTools:
    def test_bind_then_unbind(self, mock_manager):
        from labctl.core.models import ChannelState, DriverName
        from labctl.mcp_server import bind, unbind

        a = mock_manager.create_actuator("relay-bind", DriverName.LCUS1_SERIAL)
        mock_manager.add_actuator_channel(a.id, 1, default_state=ChannelState.OPEN)

        result = bind(
            sbc_name="test-sbc-1",
            purpose="recovery_mode",
            actuator="relay-bind",
            channel=1,
            mode="latch",
            active_when="closed",
            sample_phase="pre_power",
        )
        assert "bound" in result.lower()

        sbc = mock_manager.get_sbc_by_name("test-sbc-1")
        assert mock_manager.get_binding_by_target(sbc.id, "recovery_mode") is not None

        result = unbind(sbc_name="test-sbc-1", purpose="recovery_mode")
        assert "Unbound" in result
        assert mock_manager.get_binding_by_target(sbc.id, "recovery_mode") is None

    def test_bind_post_power_refused(self, mock_manager):
        from labctl.core.models import ChannelState, DriverName
        from labctl.mcp_server import bind

        a = mock_manager.create_actuator("relay-post", DriverName.LCUS1_SERIAL)
        mock_manager.add_actuator_channel(a.id, 1, default_state=ChannelState.OPEN)
        result = bind(
            sbc_name="test-sbc-1",
            purpose="recovery_mode",
            actuator="relay-post",
            channel=1,
            mode="latch",
            sample_phase="post_power",
        )
        assert result.startswith("Error: post-power bindings aren't implemented")
        sbc = mock_manager.get_sbc_by_name("test-sbc-1")
        assert mock_manager.get_binding_by_target(sbc.id, "recovery_mode") is None

    def test_bind_post_power_refused_before_claim_check(self, mock_manager):
        """A refused post_power call doesn't reach the claim checks (which
        would heartbeat the caller's claim) or the manager."""
        from labctl.core.models import ChannelState, DriverName
        from labctl.mcp_server import bind

        a = mock_manager.create_actuator("relay-early", DriverName.LCUS1_SERIAL)
        mock_manager.add_actuator_channel(a.id, 1, default_state=ChannelState.OPEN)
        with (
            patch("labctl.mcp_server._check_claim") as check,
            patch("labctl.mcp_server._check_bound_claims") as bound,
            patch.object(mock_manager, "create_binding") as create,
        ):
            result = bind(
                sbc_name="test-sbc-1",
                purpose="recovery_mode",
                actuator="relay-early",
                channel=1,
                mode="latch",
                sample_phase="post_power",
            )
        assert result.startswith("Error: post-power bindings aren't implemented")
        check.assert_not_called()
        bound.assert_not_called()
        create.assert_not_called()

    def test_bind_polarity_validation(self, mock_manager):
        from labctl.core.models import ChannelState, DriverName
        from labctl.mcp_server import bind

        a = mock_manager.create_actuator("relay-pol", DriverName.LCUS1_SERIAL)
        # default_state=open, requesting active_when=open → should refuse.
        mock_manager.add_actuator_channel(a.id, 1, default_state=ChannelState.OPEN)
        result = bind(
            sbc_name="test-sbc-1",
            purpose="recovery_mode",
            actuator="relay-pol",
            channel=1,
            mode="latch",
            active_when="open",
        )
        assert "always" in result.lower()


class TestMcpBindingVerbs:
    """Operation verbs go through claim enforcement."""

    @pytest.fixture
    def claimed_lab(self, actuator_lab, monkeypatch):
        """Pre-claim the SBC so the verbs are allowed to mutate."""
        sbc_name = actuator_lab["sbc"].name
        monkeypatch.setattr(
            "labctl.mcp_server._get_session_id",
            lambda: f"mcp-test-{sbc_name}",
        )
        monkeypatch.setattr("labctl.mcp_server._get_agent_name", lambda: "mcp-test")
        monkeypatch.setattr(
            "labctl.mcp_server._get_config",
            lambda: __import__(
                "labctl.core.config", fromlist=["load_config"]
            ).load_config(None),
        )
        actuator_lab["manager"].claim_sbc(
            sbc_name=sbc_name,
            agent_name="mcp-test",
            session_id=f"mcp-test-{sbc_name}",
            session_kind="mcp-stdio",
            duration_seconds=600,
            reason="test",
        )
        return actuator_lab

    def test_actuate_drives_through_runtime(self, claimed_lab):
        from labctl.mcp_server import actuate

        result = actuate(sbc_name="test-sbc-1", purpose="recovery_mode")
        assert "OK" in result, result

        # Driver saw the active write.
        assert claimed_lab["driver"].write_log[-1][1] is True

    def test_release_after_actuate(self, claimed_lab):
        from labctl.mcp_server import actuate, release

        actuate(sbc_name="test-sbc-1", purpose="recovery_mode")
        result = release(sbc_name="test-sbc-1", purpose="recovery_mode")
        assert "OK" in result, result

    def test_press_on_latch_returns_shape_error(self, claimed_lab):
        from labctl.mcp_server import press

        result = press(sbc_name="test-sbc-1", purpose="recovery_mode")
        assert "shape" in result.lower()
        assert "latch" in result.lower()

    def test_actuation_status(self, claimed_lab):
        from labctl.mcp_server import actuation_status

        result = actuation_status(sbc_name="test-sbc-1", purpose="recovery_mode")
        data = json.loads(result)
        assert data["binding"]["purpose"] == "recovery_mode"
        assert data["binding"]["desired_state"] == "released"


@pytest.mark.usefixtures("no_sleep")
class TestMcpRecoveryComposites:
    def test_enter_recovery_blocked_without_claim(self, actuator_lab):
        from labctl.mcp_server import enter_recovery

        result = enter_recovery(sbc_name="test-sbc-1")
        # _check_claim returns a "needs claim" message; not the OK path.
        assert "OK" not in result

    def test_enter_recovery_with_claim_runs_sequence(self, actuator_lab, monkeypatch):
        from labctl.mcp_server import enter_recovery

        # Claim setup
        monkeypatch.setattr("labctl.mcp_server._get_session_id", lambda: "mcp-recov")
        monkeypatch.setattr("labctl.mcp_server._get_agent_name", lambda: "mcp-recov")
        monkeypatch.setattr(
            "labctl.mcp_server._get_config",
            lambda: __import__(
                "labctl.core.config", fromlist=["load_config"]
            ).load_config(None),
        )
        actuator_lab["manager"].claim_sbc(
            sbc_name="test-sbc-1",
            agent_name="mcp-recov",
            session_id="mcp-recov",
            session_kind="mcp-stdio",
            duration_seconds=600,
            reason="test",
        )

        # Stub the power controller.
        class FakeController:
            def __init__(self):
                self.calls = []

            def power_off(self):
                self.calls.append("off")
                return True

            def power_on(self):
                self.calls.append("on")
                return True

        controller = FakeController()
        monkeypatch.setattr(
            "labctl.power.base.PowerController.from_plug",
            lambda plug, **kw: controller,
        )
        # Instant sleep.
        monkeypatch.setattr("labctl.actuators.runtime.time.sleep", lambda s: None)

        result = enter_recovery(sbc_name="test-sbc-1")
        assert "OK" in result, result
        assert controller.calls == ["off", "on"]


class TestMcpSdkRegistration:
    """SDK-level checks: what an MCP client actually sees (mcp 2.x MCPServer)."""

    @staticmethod
    def _run(coro_fn, *args):
        import anyio

        return anyio.run(coro_fn, *args)

    def test_counts_unchanged(self):
        """65 tools, 14 resources (8 static + 6 templates), 2 prompts."""
        from labctl.mcp_server import mcp

        assert len(self._run(mcp.list_tools)) == 65
        resources = self._run(mcp.list_resources)
        templates = self._run(mcp.list_resource_templates)
        assert len(resources) + len(templates) == 14
        assert {p.name for p in self._run(mcp.list_prompts)} == {
            "debug_sbc",
            "lab_report",
        }

    def test_sdwire_cat_result_sent_once(self):
        """sdwire_cat has no output schema, so the SDK doesn't repeat its
        result as structured content: mcp.max_read_mb is what goes on the
        wire (#79 review 7). Other tools keep theirs."""
        from labctl.mcp_server import mcp

        schemas = {t.name: t.output_schema for t in self._run(mcp.list_tools)}
        assert schemas["sdwire_cat"] is None
        assert schemas["sdwire_hash"] is not None

    def test_sdwire_cat_call_has_no_structured_copy(self):
        """Through the SDK, with claim notices: one copy of the result (the
        first block), the notices as the second, nothing structured."""
        from labctl.mcp_server import mcp

        notices = {"claim_status": {"test-sbc-1": {"held": True}}}
        with (
            patch("labctl.mcp_server._claim_notices", return_value=notices),
            patch("labctl.mcp_server._check_claim", return_value=None),
            patch("labctl.mcp_server._get_manager"),
            patch("labctl.mcp_server._sdwire_read_access", return_value=(False, None)),
            patch("labctl.mcp_server._claim_keepalive"),
            patch("labctl.mcp_server._structured_claim_advisory", return_value=[]),
            patch("labctl.sdwire.SDWireController") as ctrl_cls,
        ):
            ctrl_cls.return_value.read_file.return_value = {
                "content": "x" * 1000,
                "encoding": "text",
            }
            result = self._run(
                mcp.call_tool,
                "sdwire_cat",
                {"sbc_name": "test-sbc-1", "partition": 1, "path": "/f"},
            )

        assert not result.is_error, result
        assert result.structured_content is None
        assert len(result.content) == 2
        assert json.loads(result.content[0].text)["content"] == "x" * 1000
        assert json.loads(result.content[1].text) == notices

    def test_every_tool_has_complete_annotations(self):
        """New tools cannot skip annotations: every hint must be explicit.

        The MCP spec defaults destructiveHint/openWorldHint to true, so an
        unset hint is not a safe default — require all five fields.
        """
        from labctl.mcp_server import mcp

        missing = []
        for tool in self._run(mcp.list_tools):
            ann = tool.annotations
            if ann is None:
                missing.append(f"{tool.name}: no annotations")
                continue
            for field in (
                "title",
                "read_only_hint",
                "destructive_hint",
                "idempotent_hint",
                "open_world_hint",
            ):
                if getattr(ann, field) is None:
                    missing.append(f"{tool.name}: {field} unset")
        assert not missing, "\n".join(missing)

    def test_annotation_table_matches_registered_tools(self):
        """No stale table entries, no registered tool missing from the table."""
        from labctl.mcp_server import TOOL_ANNOTATIONS, mcp

        registered = {t.name for t in self._run(mcp.list_tools)}
        assert registered == set(TOOL_ANNOTATIONS)

    def test_registered_annotations_come_from_table(self):
        from labctl.mcp_server import TOOL_ANNOTATIONS, mcp

        for tool in self._run(mcp.list_tools):
            assert tool.annotations == TOOL_ANNOTATIONS[tool.name], tool.name

    def test_read_only_tools_are_not_destructive(self):
        from labctl.mcp_server import TOOL_ANNOTATIONS

        bad = [
            n
            for n, a in TOOL_ANNOTATIONS.items()
            if a.read_only_hint and a.destructive_hint
        ]
        assert not bad

    @pytest.mark.parametrize(
        "name",
        [
            "power_off",
            "power_cycle",
            "flash_image",
            "sdwire_update",
            "remove_sbc",
            "remove_serial_port",
            "remove_network_address",
            "remove_power_plug",
            "remove_serial_device",
            "force_release_sbc",
            "actuator_set",
            "actuator_remove",
            "enter_recovery",
        ],
    )
    def test_required_destructive_tools(self, name):
        from labctl.mcp_server import TOOL_ANNOTATIONS

        ann = TOOL_ANNOTATIONS[name]
        assert ann.destructive_hint is True
        assert ann.read_only_hint is False

    def test_annotations_serialize_camelcase_on_wire(self):
        from labctl.mcp_server import TOOL_ANNOTATIONS

        wire = TOOL_ANNOTATIONS["power_off"].model_dump(by_alias=True)
        assert wire["readOnlyHint"] is False
        assert wire["destructiveHint"] is True
        assert wire["openWorldHint"] is True

    def test_tool_call_routes_through_sdk(self, claims_env):
        """A call via the SDK returns exactly what the direct call returns."""
        from labctl.mcp_server import list_claims, mcp

        result = self._run(mcp.call_tool, "list_claims", {})
        assert not result.is_error
        assert result.content[0].text == list_claims()
        assert json.loads(result.content[0].text) == {"active_claims": []}

    @pytest.mark.parametrize(
        "uri,check",
        [
            # Static URIs must win over the sibling {sbc_name} templates.
            ("lab://claims/metrics", lambda d: isinstance(d, dict)),
            ("lab://activity/recent", lambda d: isinstance(d, list)),
            ("lab://claims/history/test-sbc-1", lambda d: isinstance(d, list)),
            ("lab://claims/test-sbc-1", lambda d: d["claimed"] is False),
            ("lab://sbcs/test-sbc-1", lambda d: d["name"] == "test-sbc-1"),
        ],
    )
    def test_resource_uri_routing(self, claims_env, uri, check):
        """mcp 2.x changed template matching (RFC 6570); pin our URIs."""
        from labctl.mcp_server import mcp

        contents = list(self._run(mcp.read_resource, uri))
        assert len(contents) == 1
        assert check(json.loads(contents[0].content))


class TestMcpToolSerialization:
    """mcp 2.x runs sync tools on worker threads; we keep 1.x serial semantics."""

    def test_tool_calls_do_not_overlap(self):
        import threading
        import time

        from labctl.mcp_server import _with_mcp_activity

        active = 0
        peak = 0
        guard = threading.Lock()

        @_with_mcp_activity
        def slow_tool():
            nonlocal active, peak
            with guard:
                active += 1
                peak = max(peak, active)
            time.sleep(0.05)
            with guard:
                active -= 1

        threads = [threading.Thread(target=slow_tool) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert peak == 1

    # Identifiers that mean "this handler talks to hardware or the network".
    _HARDWARE_ACCESS = (
        r"PowerController|HealthChecker|SDWireController|capture_serial|"
        r"send_serial|subprocess|socket|requests\.|get_driver|probe_actuator"
    )

    @staticmethod
    def _is_serialized(fn):
        from labctl.mcp_server import _serialized

        return fn.__code__ is _serialized(lambda: None).__code__

    def test_hardware_resources_take_the_lock(self):
        """Every resource that touches hardware must be @_serialized.

        mcp 2.x runs resources on worker threads too, so an unlocked
        lab://power read could interleave with power_cycle on the same plug.
        DB-only resources stay unlocked.
        """
        import inspect
        import re

        import anyio

        import labctl.mcp_server as server

        hw = re.compile(self._HARDWARE_ACCESS)
        resources = anyio.run(server.mcp.list_resources) + anyio.run(
            server.mcp.list_resource_templates
        )
        hardware, unlocked = set(), []
        for r in resources:
            fn = getattr(server, r.name)
            touches_hw = bool(hw.search(inspect.getsource(inspect.unwrap(fn))))
            if touches_hw:
                hardware.add(r.name)
            if touches_hw != self._is_serialized(fn):
                unlocked.append(f"{r.name}: hardware={touches_hw}")
        assert not unlocked, unlocked
        # Pin today's set so a change here is a deliberate decision.
        assert hardware == {"get_power_state", "get_health", "get_status_overview"}

    def test_locked_resource_waits_for_running_tool(self, mock_manager):
        """A lab://power read blocks while a tool holds the hardware lock."""
        import threading

        from labctl.mcp_server import _HARDWARE_LOCK, get_power_state

        done = threading.Event()

        def read():
            get_power_state("test-sbc-2")  # no plug: returns without hardware
            done.set()

        with _HARDWARE_LOCK:  # stand-in for an in-flight tool call
            t = threading.Thread(target=read)
            t.start()
            assert not done.wait(0.2), "resource ran while the lock was held"
        assert done.wait(5), "resource never ran after the lock was released"
        t.join()


class TestMcpRunServer:
    """run_server must pass host/port through to the SDK."""

    @pytest.fixture
    def run_env(self):
        from labctl.core.config import Config

        with (
            patch("labctl.mcp_server.mcp") as fake_mcp,
            patch("labctl.mcp_server._start_expiry_thread"),
            patch("atexit.register"),
            patch("labctl.mcp_server._get_config", return_value=Config()),
        ):
            yield fake_mcp

    def test_unknown_confirm_exemption_warned_at_startup(self, run_env, caplog):
        """A typo in mcp.confirm_exempt fails safe but must not be silent."""
        import logging

        from labctl.core.config import Config
        from labctl.mcp_server import run_server

        config = Config()
        config.mcp.confirm_exempt = ["serial_send", "power_of"]
        with (
            patch("labctl.mcp_server._get_config", return_value=config),
            caplog.at_level(logging.WARNING, logger="labctl.mcp_server"),
        ):
            run_server(transport="stdio")

        assert "unknown tool name(s), ignored: power_of" in caplog.text
        assert "serial_send" not in caplog.text

    def test_http_passes_port_and_default_host(self, run_env):
        from labctl.mcp_server import run_server

        with patch("labctl.mcp_server._serve_http") as serve:
            run_server(transport="http", http_port=8080)
        serve.assert_called_once()
        host, port, security, tls = serve.call_args.args
        assert (host, port, tls) == ("127.0.0.1", 8080, None)
        assert security.enable_dns_rebinding_protection
        run_env.run.assert_not_called()

    def test_http_passes_custom_host(self, run_env):
        """A non-loopback host needs auth (tests/unit/test_mcp_http_auth.py)."""
        from labctl.core.config import Config, UserConfig
        from labctl.mcp_server import run_server

        config = Config()
        config.auth.enabled = True
        config.auth.users = [UserConfig(username="u", api_key="k" * 32)]
        with (
            patch("labctl.mcp_server._get_config", return_value=config),
            patch("labctl.mcp_server._serve_http") as serve,
        ):
            run_server(transport="http", http_port=9123, host="0.0.0.0")
        assert serve.call_args.args[:2] == ("0.0.0.0", 9123)

    def test_stdio(self, run_env):
        from labctl.mcp_server import run_server

        run_server(transport="stdio")
        run_env.run.assert_called_once_with(transport="stdio")

    def test_unknown_transport_rejected_before_side_effects(self, run_env):
        from labctl.mcp_server import run_server

        with pytest.raises(ValueError):
            run_server(transport="carrier-pigeon")
        run_env.run.assert_not_called()


class TestMcpCliCommand:
    """`labctl mcp` CLI flag plumbing."""

    def test_config_flag_reaches_mcp_server(self, tmp_path, monkeypatch):
        """`labctl -c FILE mcp` must make the MCP server read FILE.

        Review #3 of #14: the server calls load_config() itself, so -c was
        ignored and ~/.config/labctl/config.yaml won (the systemd unit's
        `-c /etc/labctl/config.yaml` had no effect). Here a user config with
        a different allowlist exists and must lose to -c.
        """
        from click.testing import CliRunner

        from labctl.cli import main

        home = tmp_path / "home"
        (home / ".config" / "labctl").mkdir(parents=True)
        (home / ".config" / "labctl" / "config.yaml").write_text(
            "mcp:\n  allowed_read_paths: [/from/user/config]\n"
        )
        explicit = tmp_path / "explicit.yaml"
        explicit.write_text(
            f"database_path: {tmp_path / 'x.db'}\n"
            "mcp:\n  allowed_read_paths: [/from/explicit/config]\n"
        )
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
        seen = {}

        def fake_run_server(**kwargs):
            from labctl.mcp_server import _get_config

            seen["read"] = _get_config().mcp.allowed_read_paths

        with patch("labctl.mcp_server.run_server", side_effect=fake_run_server):
            result = CliRunner().invoke(main, ["-c", str(explicit), "mcp"])

        assert result.exit_code == 0, result.output
        assert seen["read"] == ["/from/explicit/config"]

        # Review #8 of #14: if the -c file breaks mid-session, the server
        # must never fall back to the user config. (A running server also
        # pins it and keeps the last good contents: test_mcp_http_auth.)
        from labctl.mcp_server import _get_config

        explicit.write_text("mcp: [unclosed\n")
        assert _get_config().mcp.allowed_read_paths == []

    def test_http_with_host(self):
        from click.testing import CliRunner

        from labctl.cli import main

        with patch("labctl.mcp_server.run_server") as run:
            result = CliRunner().invoke(
                main, ["mcp", "--http", "8080", "--host", "0.0.0.0"]
            )
        assert result.exit_code == 0, result.output
        run.assert_called_once_with(
            transport="http", http_port=8080, host="0.0.0.0", cert=None, key=None
        )

    def test_http_default_host_is_loopback(self):
        from click.testing import CliRunner

        from labctl.cli import main

        with patch("labctl.mcp_server.run_server") as run:
            result = CliRunner().invoke(main, ["mcp", "--http", "8080"])
        assert result.exit_code == 0, result.output
        run.assert_called_once_with(
            transport="http", http_port=8080, host="127.0.0.1", cert=None, key=None
        )
        assert "127.0.0.1:8080" in result.output

    def test_stdio_default(self):
        from click.testing import CliRunner

        from labctl.cli import main

        with patch("labctl.mcp_server.run_server") as run:
            result = CliRunner().invoke(main, ["mcp"])
        assert result.exit_code == 0, result.output
        run.assert_called_once_with(transport="stdio")

    def test_missing_mcp_extra_gives_install_hint(self, absent_packages, monkeypatch):
        """A bare `pip install embedded-lab-control` has no mcp SDK."""
        import sys

        from click.testing import CliRunner

        from labctl.cli import main

        # Dropping labctl.mcp_server forces the CLI to re-import it against
        # the missing SDK; monkeypatch puts it back afterwards.
        absent_packages("mcp")
        monkeypatch.delitem(sys.modules, "labctl.mcp_server", raising=False)
        result = CliRunner().invoke(main, ["mcp"])
        assert result.exit_code == 1
        assert "embedded-lab-control[mcp]" in result.output
        assert "Traceback" not in result.output


@pytest.mark.confirmation
class TestDestructiveConfirmation:
    """Two-step confirmation for destructive MCP tools (D012)."""

    @pytest.fixture
    def env(self, mock_manager):
        """test-sbc-1 has a plug; power controller and config are fakes."""
        from labctl.core.config import Config

        config = Config()
        power = MagicMock()
        power.power_off.return_value = True
        with (
            patch("labctl.mcp_server._get_config", return_value=config),
            patch("labctl.power.base.PowerController.from_plug", return_value=power),
        ):
            yield config, power

    @staticmethod
    def _plan(result):
        data = json.loads(result)
        assert data["status"] == "confirmation_required", data
        return data

    def test_serial_send_plan_shows_exact_bytes(self, mock_manager):
        """The plan shows what reaches the wire, so a dropped ESC is
        visible before confirming (#33)."""
        from labctl.mcp_server import serial_send
        from labctl.serial.capture import SendResult

        with patch(
            "labctl.serial.capture.send_serial_data",
            return_value=SendResult(sent=True, bytes_sent=5),
        ) as send:
            plan = self._plan(serial_send(port_name="sbc1-console", keys=["F11"]))
            assert plan["will_do"] == {"bytes_hex": "1b 5b 32 33 7e", "byte_count": 5}
            send.assert_not_called()
            serial_send(
                port_name="sbc1-console",
                keys=["F11"],
                confirm_token=plan["confirm_token"],
            )
        assert send.call_args.kwargs["data"] == [b"\x1b[23~"]

    def test_confirm_previews_are_destructive_tools(self):
        """A preview for a tool that isn't destructive would never run."""
        from labctl import mcp_server

        assert "serial_send" in mcp_server._CONFIRM_PREVIEWS
        assert set(mcp_server._CONFIRM_PREVIEWS) <= mcp_server._DESTRUCTIVE_TOOLS

    def test_serial_send_bad_key_gets_no_token(self, mock_manager):
        from labctl.mcp_server import serial_send

        result = serial_send(port_name="sbc1-console", keys=["F13"])
        assert result.startswith("Error: unknown key")
        assert "confirm_token" not in result

    def test_first_call_does_nothing_and_returns_plan(self, env):
        from labctl.mcp_server import power_off

        _, power = env
        plan = self._plan(power_off(sbc_name="test-sbc-1"))

        power.power_off.assert_not_called()
        assert plan["tool"] == "power_off"
        assert plan["arguments"] == {"sbc_name": "test-sbc-1"}
        assert plan["confirm_token"] and plan["expires_in_seconds"] == 120
        assert "NOT been performed" in plan["message"]

    def test_second_call_with_token_acts(self, env):
        from labctl.mcp_server import power_off

        _, power = env
        token = self._plan(power_off(sbc_name="test-sbc-1"))["confirm_token"]
        result = power_off(sbc_name="test-sbc-1", confirm_token=token)

        assert result.startswith("Power OFF: test-sbc-1")
        power.power_off.assert_called_once()

    def test_token_is_single_use(self, env):
        from labctl.mcp_server import power_off

        _, power = env
        token = self._plan(power_off(sbc_name="test-sbc-1"))["confirm_token"]
        power_off(sbc_name="test-sbc-1", confirm_token=token)
        again = json.loads(power_off(sbc_name="test-sbc-1", confirm_token=token))

        assert again["status"] == "confirmation_failed"
        assert "already-used" in again["error"]
        assert power.power_off.call_count == 1

    def test_token_bound_to_authenticated_user(self, env):
        """Over authenticated HTTP, another user can't spend the token."""
        from labctl.mcp_server import power_off

        _, power = env
        with patch("labctl.mcp_server._authenticated_user", return_value="alice"):
            token = self._plan(power_off(sbc_name="test-sbc-1"))["confirm_token"]
        with patch("labctl.mcp_server._authenticated_user", return_value="bob"):
            stolen = json.loads(power_off(sbc_name="test-sbc-1", confirm_token=token))
        assert stolen["status"] == "confirmation_failed"
        assert "different user" in stolen["error"]
        power.power_off.assert_not_called()

        with patch("labctl.mcp_server._authenticated_user", return_value="alice"):
            token = self._plan(power_off(sbc_name="test-sbc-1"))["confirm_token"]
            result = power_off(sbc_name="test-sbc-1", confirm_token=token)
        assert result.startswith("Power OFF: test-sbc-1")

    def test_other_users_attempt_does_not_burn_token(self, env):
        """A token leaked to another user stays valid for its owner."""
        from labctl.mcp_server import power_off

        _, power = env
        with patch("labctl.mcp_server._authenticated_user", return_value="alice"):
            token = self._plan(power_off(sbc_name="test-sbc-1"))["confirm_token"]
        with patch("labctl.mcp_server._authenticated_user", return_value="bob"):
            power_off(sbc_name="test-sbc-1", confirm_token=token)
        with patch("labctl.mcp_server._authenticated_user", return_value="alice"):
            result = power_off(sbc_name="test-sbc-1", confirm_token=token)
        assert result.startswith("Power OFF: test-sbc-1")

    def test_token_bound_to_arguments(self, env):
        """A token for one SBC can't be spent on another; it's consumed."""
        from labctl.mcp_server import power_off

        _, power = env
        token = self._plan(power_off(sbc_name="test-sbc-1"))["confirm_token"]
        wrong = json.loads(power_off(sbc_name="test-sbc-2", confirm_token=token))
        retry = json.loads(power_off(sbc_name="test-sbc-1", confirm_token=token))

        assert wrong["status"] == "confirmation_failed"
        assert "different call" in wrong["error"]
        assert retry["status"] == "confirmation_failed"  # consumed by the miss
        power.power_off.assert_not_called()

    def test_token_bound_to_tool(self, env):
        from labctl.mcp_server import power_cycle, power_off

        _, power = env
        token = self._plan(power_off(sbc_name="test-sbc-1"))["confirm_token"]
        result = json.loads(
            power_cycle(sbc_name="test-sbc-1", delay=3.0, confirm_token=token)
        )

        assert result["status"] == "confirmation_failed"
        power.power_off.assert_not_called()
        power.power_on.assert_not_called()

    def test_defaults_are_part_of_the_binding(self, env):
        """power_cycle(delay omitted) == power_cycle(delay=None): same call."""
        from labctl.mcp_server import power_cycle

        _, power = env
        power.power_off.return_value = True
        power.power_on.return_value = True
        token = self._plan(power_cycle(sbc_name="test-sbc-1"))["confirm_token"]
        with patch("labctl.actuators.runtime.time.sleep"):
            power_cycle(sbc_name="test-sbc-1", delay=None, confirm_token=token)

        power.power_on.assert_called_once()

    def test_expired_token_refused(self, env):
        from labctl import mcp_server
        from labctl.mcp_server import power_off

        _, power = env
        token = self._plan(power_off(sbc_name="test-sbc-1"))["confirm_token"]
        later = mcp_server._time_mod.monotonic() + 121
        with patch.object(mcp_server._time_mod, "monotonic", return_value=later):
            result = json.loads(power_off(sbc_name="test-sbc-1", confirm_token=token))

        assert result["status"] == "confirmation_failed"
        assert "expired" in result["error"]
        power.power_off.assert_not_called()

    def test_expired_tokens_are_dropped_when_one_is_issued(self, env):
        """Tokens never redeemed don't pile up: issuing one drops those
        past their expiry, and keeps those still live."""
        from labctl import mcp_server
        from labctl.mcp_server import power_off

        stale = self._plan(power_off(sbc_name="test-sbc-1"))["confirm_token"]
        later = mcp_server._time_mod.monotonic() + 60
        with patch.object(mcp_server._time_mod, "monotonic", return_value=later):
            live = self._plan(power_off(sbc_name="test-sbc-1"))["confirm_token"]
        assert {stale, live} <= set(mcp_server._pending_confirmations)

        later = mcp_server._time_mod.monotonic() + 121
        with patch.object(mcp_server._time_mod, "monotonic", return_value=later):
            fresh = self._plan(power_off(sbc_name="test-sbc-1"))["confirm_token"]

        assert stale not in mcp_server._pending_confirmations
        assert {live, fresh} <= set(mcp_server._pending_confirmations)

    def test_unknown_token_refused(self, env):
        from labctl.mcp_server import power_off

        _, power = env
        result = json.loads(power_off(sbc_name="test-sbc-1", confirm_token="nope"))

        assert result["status"] == "confirmation_failed"
        power.power_off.assert_not_called()

    def test_non_destructive_tool_never_asks(self, env):
        from labctl.mcp_server import power_on

        _, power = env
        power.power_on.return_value = True
        assert power_on(sbc_name="test-sbc-1").startswith("Power ON")

    def test_disabled_by_config(self, env):
        from labctl.mcp_server import power_off

        config, power = env
        config.mcp.confirm_destructive = False

        assert power_off(sbc_name="test-sbc-1").startswith("Power OFF")

    def test_exempt_tool_skips_confirmation_only_for_itself(self, env):
        from labctl.mcp_server import power_cycle, power_off

        config, power = env
        config.mcp.confirm_exempt = ["power_off"]

        assert power_off(sbc_name="test-sbc-1").startswith("Power OFF")
        self._plan(power_cycle(sbc_name="test-sbc-1"))
        power.power_off.assert_called_once()  # the exempt power_off only
        power.power_on.assert_not_called()

    def test_every_destructive_tool_requires_confirmation(self):
        """Enforcement: the destructive set comes from the annotation table,
        and exactly those tools expose confirm_token in their MCP schema."""
        import anyio

        from labctl.mcp_server import _DESTRUCTIVE_TOOLS, TOOL_ANNOTATIONS, mcp

        expected = {n for n, a in TOOL_ANNOTATIONS.items() if a.destructive_hint}
        assert _DESTRUCTIVE_TOOLS == expected
        for tool in anyio.run(mcp.list_tools):
            has_token = "confirm_token" in tool.input_schema["properties"]
            assert has_token == (tool.name in expected), tool.name
            if has_token:
                assert "DESTRUCTIVE" in tool.description

    def test_expiry_judged_on_arrival_not_after_lock_wait(self, env):
        """Review #3 of #15: a confirming call that arrives in time must not
        be refused as expired just because it queued behind a long tool
        (boot_test, flash) holding the hardware lock."""
        import threading
        import time

        from labctl import mcp_server
        from labctl.mcp_server import _HARDWARE_LOCK, power_off

        _, power = env
        token = self._plan(power_off(sbc_name="test-sbc-1"))["confirm_token"]
        box = {}

        def confirm():
            box["result"] = power_off(sbc_name="test-sbc-1", confirm_token=token)

        with _HARDWARE_LOCK:  # a long tool call is running
            t = threading.Thread(target=confirm)
            t.start()
            # The token must be checked and consumed on arrival, *while* the
            # lock is still held (before, redemption waited for the lock, so
            # a long wait could push it past the TTL).
            deadline = time.monotonic() + 5
            while token in mcp_server._pending_confirmations:
                assert time.monotonic() < deadline, "token not redeemed on arrival"
                time.sleep(0.01)
            assert "result" not in box  # ...but the action waits for the lock
        t.join(5)

        assert box["result"].startswith("Power OFF"), box["result"]
        power.power_off.assert_called_once()

    def test_description_warns_first_call_may_act(self):
        """Confirmation can be exempted/disabled in config, so the tool
        description must not promise a harmless first call."""
        import anyio

        from labctl.mcp_server import mcp

        tools = {t.name: t for t in anyio.run(mcp.list_tools)}
        desc = tools["serial_send"].description
        assert "By default this requires confirmation" in desc
        assert "the action WAS performed" in desc
        assert "Never call this just to preview" in desc

    def test_two_step_flow_through_the_sdk(self, env):
        """What a real MCP client sees: plan, then act with the token."""
        import anyio

        from labctl.mcp_server import mcp

        _, power = env
        first = anyio.run(mcp.call_tool, "power_off", {"sbc_name": "test-sbc-1"})
        token = json.loads(first.content[0].text)["confirm_token"]
        power.power_off.assert_not_called()

        second = anyio.run(
            mcp.call_tool,
            "power_off",
            {"sbc_name": "test-sbc-1", "confirm_token": token},
        )
        assert second.content[0].text.startswith("Power OFF")
        power.power_off.assert_called_once()


# ---------------------------------------------------------------------------
# D013: claims on configuration tools, roles, owners, require_claim
# ---------------------------------------------------------------------------


def _hold(manager, owner="alice", session_id="mcp-http:1-1:alice"):
    return manager.claim_sbc(
        sbc_name="test-sbc-1",
        agent_name=owner,
        session_id=session_id,
        session_kind="mcp-http",
        duration_seconds=600,
        reason="holding",
        owner=owner,
    )


CONFIG_TOOL_CALLS = [
    ("update_sbc", {"name": "test-sbc-1", "description": "x"}),
    (
        "assign_serial_port",
        {"sbc_name": "test-sbc-1", "port_type": "jtag", "device": "/dev/lab/x"},
    ),
    (
        "assign_power_plug",
        {"sbc_name": "test-sbc-1", "plug_type": "tasmota", "address": "10.0.0.9"},
    ),
    (
        "set_network_address",
        {"sbc_name": "test-sbc-1", "address_type": "wifi", "ip_address": "10.0.0.8"},
    ),
    ("remove_serial_port", {"sbc_name": "test-sbc-1"}),
    ("remove_network_address", {"sbc_name": "test-sbc-1"}),
    ("remove_power_plug", {"sbc_name": "test-sbc-1"}),
    ("sdwire_assign", {"sbc_name": "test-sbc-1", "device_name": "sdwire-1"}),
    ("sdwire_unassign", {"sbc_name": "test-sbc-1"}),
    ("unbind", {"sbc_name": "test-sbc-1", "purpose": "recovery_mode"}),
    (
        "bind",
        {
            "sbc_name": "test-sbc-1",
            "purpose": "reset",
            "actuator": "relay-1",
            "channel": 1,
            "mode": "latch",
        },
    ),
]


class TestMcpConfigToolsHonourClaims:
    @pytest.mark.parametrize("tool,kwargs", CONFIG_TOOL_CALLS)
    def test_refused_under_other_users_claim(self, claims_env, tool, kwargs):
        import labctl.mcp_server as srv

        if tool == "bind":  # bind looks the relay up before the claim
            from labctl.core.models import ChannelState, DriverName

            relay = claims_env.create_actuator(
                "relay-1", DriverName.LCUS1_SERIAL, device_path="/dev/lab/r1"
            )
            claims_env.add_actuator_channel(
                relay.id, 1, default_state=ChannelState.OPEN
            )
        _hold(claims_env)
        before = claims_env.get_sbc_by_name("test-sbc-1")
        with patch("labctl.mcp_server._authenticated_user", return_value="bob"):
            result = json.loads(getattr(srv, tool)(**kwargs))
        assert result["error"] == "sbc_claimed"
        after = claims_env.get_sbc_by_name("test-sbc-1")
        assert after.to_dict() == before.to_dict()

    @pytest.mark.parametrize(
        "tool,kwargs",
        [c for c in CONFIG_TOOL_CALLS if c[0] not in ("bind", "unbind")],
    )
    def test_allowed_for_claim_owner(self, claims_env, tool, kwargs):
        import labctl.mcp_server as srv

        _hold(claims_env)
        with patch("labctl.mcp_server._authenticated_user", return_value="alice"):
            result = getattr(srv, tool)(**kwargs)
        assert "sbc_claimed" not in result


class TestMcpActuatorToolsHonourClaims:
    @pytest.fixture
    def env(self, actuator_lab, claims_env, monkeypatch):
        import labctl.mcp_server as srv

        srv._get_config().mcp.allow_admin_actuator_ops = True
        _hold(actuator_lab["manager"])
        monkeypatch.setattr(srv, "_authenticated_user", lambda: "bob")
        return actuator_lab

    def test_actuator_set_on_bound_channel_refused(self, env):
        from labctl.mcp_server import actuator_set

        result = json.loads(actuator_set(name="relay-1", channel=1, state="closed"))
        assert result["error"] == "sbc_claimed"
        channel = env["manager"].get_actuator_channel(env["actuator"].id, 1)
        assert channel.last_state is None

    def test_actuator_remove_with_bound_channel_refused(self, env):
        from labctl.mcp_server import actuator_remove

        result = json.loads(actuator_remove(name="relay-1"))
        assert result["error"] == "sbc_claimed"
        assert env["manager"].get_actuator_by_name("relay-1") is not None

    def test_removing_unbound_duplicate_record_allowed(self, env):
        from labctl.core.models import ChannelState, DriverName
        from labctl.mcp_server import actuator_remove

        dup = env["manager"].create_actuator(
            "relay-1-dup",
            DriverName.LCUS1_SERIAL,
            device_path=env["actuator"].device_path,
        )
        env["manager"].add_actuator_channel(dup.id, 1, default_state=ChannelState.OPEN)
        assert "Removed" in actuator_remove(name="relay-1-dup")

    def test_bind_and_unbind_refused(self, env):
        from labctl.mcp_server import unbind

        assert json.loads(unbind("test-sbc-1", "recovery_mode"))["error"] == (
            "sbc_claimed"
        )
        assert env["manager"].list_bindings()

    def test_bind_to_claimed_boards_channel_refused(self, env):
        from labctl.mcp_server import bind

        env["manager"].create_sbc(name="other-sbc")
        result = json.loads(bind("other-sbc", "reset", "relay-1", 1, "latch"))
        assert result["error"] == "sbc_claimed"
        assert result["sbc_name"] == "test-sbc-1"
        assert "shares hardware with 'other-sbc'" in result["message"]


class TestMcpSharedHardwareHonoursClaims:
    """A claimed board's plug, SDWire or console can't be attached to
    another board and driven from there."""

    @pytest.fixture
    def env(self, claims_env, monkeypatch):
        import labctl.mcp_server as srv
        from labctl.core.models import PlugType, PortType

        board = claims_env.get_sbc_by_name("test-sbc-1")
        claims_env.assign_power_plug(
            sbc_id=board.id,
            plug_type=PlugType.KASA,
            address="10.0.0.5",
            plug_index=2,
        )
        claims_env.assign_serial_port(
            sbc_id=board.id,
            port_type=PortType.CONSOLE,
            device_path="/dev/lab/b-console",
        )
        sdwire = claims_env.create_sdwire_device("sdw-1", "SN-1")
        claims_env.assign_sdwire(board.id, sdwire.id)
        claims_env.create_sbc(name="spare")
        _hold(claims_env)
        monkeypatch.setattr(srv, "_authenticated_user", lambda: "bob")
        return claims_env

    def test_plug_refused(self, env):
        from labctl.mcp_server import assign_power_plug

        result = json.loads(assign_power_plug("spare", "kasa", "10.0.0.5 ", 2))
        assert result["error"] == "sbc_claimed"
        assert result["sbc_name"] == "test-sbc-1"
        assert "shares hardware with 'spare'" in result["message"]
        assert env.get_sbc_by_name("spare").power_plug is None

    def test_refused_assign_does_not_heartbeat_own_claim(self, env):
        from labctl.mcp_server import assign_power_plug

        env.claim_sbc(
            sbc_name="spare",
            agent_name="bob",
            session_id="s-bob",
            session_kind="mcp-http",
            duration_seconds=600,
            reason="x",
            owner="bob",
        )
        env.db.execute_modify(
            "UPDATE claims SET last_activity = '2000-01-01 00:00:00'"
            " WHERE session_id = 's-bob'"
        )
        before = env.get_active_claim("spare").last_activity
        result = json.loads(assign_power_plug("spare", "kasa", "10.0.0.5", 2))
        assert result["error"] == "sbc_claimed"
        assert env.get_active_claim("spare").last_activity == before

    def test_other_outlet_allowed(self, env):
        from labctl.mcp_server import assign_power_plug

        assert "Assigned" in assign_power_plug("spare", "kasa", "10.0.0.5", 3)

    def test_sdwire_refused(self, env):
        from labctl.mcp_server import sdwire_assign

        result = json.loads(sdwire_assign("spare", "sdw-1"))
        assert result["error"] == "sbc_claimed"

    def test_serial_device_refused(self, env):
        from labctl.mcp_server import assign_serial_port

        result = json.loads(
            assign_serial_port("spare", "console", "/dev/lab/b-console")
        )
        assert result["error"] == "sbc_claimed"

    def test_holder_may_share(self, env, monkeypatch):
        import labctl.mcp_server as srv

        monkeypatch.setattr(srv, "_authenticated_user", lambda: "alice")
        assert "Assigned" in srv.sdwire_assign("spare", "sdw-1")

    def test_operating_a_board_sharing_a_claimed_plug_refused(self, env):
        from labctl.core.models import PlugType
        from labctl.mcp_server import power_off

        env.assign_power_plug(
            sbc_id=env.get_sbc_by_name("spare").id,
            plug_type=PlugType.KASA,
            address="10.0.0.5",
            plug_index=2,
        )
        with patch("labctl.power.base.PowerController.from_plug") as power:
            result = json.loads(power_off("spare"))
        assert result["error"] == "sbc_claimed"
        assert result["sbc_name"] == "test-sbc-1"
        assert "shares hardware" in result["message"]
        power.assert_not_called()

    def _share_plug(self, env):
        from labctl.core.models import PlugType

        env.assign_power_plug(
            sbc_id=env.get_sbc_by_name("spare").id,
            plug_type=PlugType.KASA,
            address="10.0.0.5",
            plug_index=2,
        )

    def test_config_tools_ignore_sharers_claims(self, env):
        from labctl.mcp_server import remove_power_plug, update_sbc

        self._share_plug(env)
        assert "Error" not in update_sbc("spare", description="x")
        assert "sbc_claimed" not in remove_power_plug("spare")

    def test_shared_hardware_refusal_keeps_remembered_custody_id(self, env):
        from labctl import mcp_server
        from labctl.mcp_server import claim_sbc

        env.create_sbc(name="free")
        claimed = json.loads(claim_sbc("free", reason="x", custody_id="task-42"))
        assert claimed["status"] == "claimed"
        self._share_plug(env)
        refused = json.loads(claim_sbc("spare", reason="x", custody_id="other"))
        assert refused["error"] == "sbc_claimed"
        assert json.loads(claim_sbc("spare", reason="x"))["error"] == "sbc_claimed"
        assert mcp_server._given_custody_id(None, "free") == "task-42"
        assert mcp_server._given_custody_id(None, "spare") is None

    def test_claiming_a_board_sharing_a_claimed_plug_refused(self, env):
        from labctl.mcp_server import claim_sbc

        self._share_plug(env)
        result = json.loads(claim_sbc("spare", reason="x"))
        assert result["error"] == "sbc_claimed"
        assert result["sbc_name"] == "test-sbc-1"
        assert "shares hardware with 'spare'" in result["message"]
        assert env.get_active_claim("spare") is None

    def test_reclaiming_own_board_renews_despite_claimed_sharer(self, env):
        import labctl.mcp_server as srv

        self._share_plug(env)
        env.claim_sbc(
            sbc_name="spare",
            agent_name="bob",
            session_id="s-bob",
            session_kind="mcp-http",
            duration_seconds=60,
            reason="x",
            owner="bob",
        )
        # test-sbc-1 (sharing spare's plug) is alice's; bob re-claims spare.
        result = json.loads(srv.claim_sbc("spare", duration_minutes=60, reason="y"))
        assert result["status"] == "already_claimed"
        assert env.get_active_claim("spare").duration_seconds == 3600

    def test_bad_plug_type_does_not_heartbeat(self, env):
        from labctl.mcp_server import assign_power_plug

        env.claim_sbc(
            sbc_name="spare",
            agent_name="bob",
            session_id="s-bob",
            session_kind="mcp-http",
            duration_seconds=600,
            reason="x",
            owner="bob",
        )
        env.db.execute_modify(
            "UPDATE claims SET last_activity = '2000-01-01 00:00:00'"
            " WHERE session_id = 's-bob'"
        )
        before = env.get_active_claim("spare").last_activity
        assert assign_power_plug("spare", "tasmotta", "10.0.0.8").startswith("Error")
        assert env.get_active_claim("spare").last_activity == before

    def test_stale_unswept_claim_does_not_skip_sharer_check(self, env):
        """A long-expired, not yet swept claim on the board is replaced by
        claim_sbc's sweep; the sharer check must still refuse."""
        from labctl.mcp_server import claim_sbc

        self._share_plug(env)
        env.claim_sbc(
            sbc_name="spare",
            agent_name="carol",
            session_id="s-carol",
            session_kind="mcp-http",
            duration_seconds=600,
            reason="x",
            owner="carol",
        )
        env.db.execute_modify(
            "UPDATE claims SET expires_at = '2000-01-01 00:00:00'"
            " WHERE session_id = 's-carol'"
        )
        result = json.loads(claim_sbc("spare", reason="x"))
        assert result["error"] == "sbc_claimed"
        assert result["sbc_name"] == "test-sbc-1"
        assert env.get_active_claim("spare") is None

    def test_refused_reclaim_keeps_own_grace_period_claim(self, env):
        from labctl.mcp_server import claim_sbc

        self._share_plug(env)
        env.claim_sbc(
            sbc_name="spare",
            agent_name="bob",
            session_id="s-bob",
            session_kind="mcp-http",
            duration_seconds=600,
            reason="x",
            owner="bob",
        )
        env.db.execute_modify(
            "UPDATE claims SET expires_at = ? WHERE session_id = 's-bob'",
            (env._fmt_ts(datetime.now(timezone.utc) - timedelta(seconds=5)),),
        )
        result = json.loads(claim_sbc("spare", reason="y"))
        assert result["error"] == "sbc_claimed"
        assert result["sbc_name"] == "test-sbc-1"
        assert env.get_open_claim("spare").session_id == "s-bob"
        assert not any(
            c.released_at for c in env.list_claim_history("spare") if c.reason == "y"
        )

    def test_claiming_a_claimed_board_names_that_board_first(self, env):
        from labctl.mcp_server import claim_sbc

        self._share_plug(env)
        env.claim_sbc(
            sbc_name="spare",
            agent_name="carol",
            session_id="s-carol",
            session_kind="mcp-http",
            duration_seconds=600,
            reason="x",
            owner="carol",
        )
        result = json.loads(claim_sbc("spare", reason="x"))
        assert result["sbc_name"] == "spare"
        assert result["claim"]["owner"] == "carol"

    def test_require_claim_not_extended_to_unclaimed_sharers(self, env, monkeypatch):
        import labctl.mcp_server as srv

        srv._get_config().claims.require_claim = True
        env.release_claim("test-sbc-1", "mcp-http:1-1:alice")
        env.claim_sbc(
            sbc_name="spare",
            agent_name="bob",
            session_id="s-bob",
            session_kind="mcp-http",
            duration_seconds=600,
            reason="x",
            owner="bob",
        )
        # sdw-1 is test-sbc-1's (unclaimed): bob needn't claim it too.
        assert "Assigned" in srv.sdwire_assign("spare", "sdw-1")


class TestMcpRoles:
    def test_agent_cannot_force_release(self, claims_env):
        from labctl.mcp_server import force_release_sbc

        _hold(claims_env)
        with (
            patch("labctl.mcp_server._authenticated_user", return_value="bob"),
            patch("labctl.mcp_server._caller_is_operator", return_value=False),
        ):
            result = json.loads(force_release_sbc("test-sbc-1", "mine now"))
        assert result["error"] == "not_operator"
        assert claims_env.get_active_claim("test-sbc-1") is not None

    def test_operator_can_force_release(self, claims_env):
        from labctl.mcp_server import force_release_sbc

        _hold(claims_env)
        with patch("labctl.mcp_server._authenticated_user", return_value="op"):
            result = json.loads(force_release_sbc("test-sbc-1", "stuck agent"))
        assert result["status"] == "force_released"
        released = claims_env.list_claim_history("test-sbc-1")[0]
        assert released.released_by == "op"

    def test_agent_hints_omit_force_release(self, claims_env):
        from labctl.mcp_server import power_on

        _hold(claims_env)
        with (
            patch("labctl.mcp_server._authenticated_user", return_value="bob"),
            patch("labctl.mcp_server._caller_is_operator", return_value=False),
        ):
            result = json.loads(power_on("test-sbc-1"))
        assert not any("force_release" in h for h in result["hints"])

    def test_recovery_controller_error_returns_error(self, claims_env):
        from labctl.mcp_server import _run_recovery_composite

        with patch(
            "labctl.power.PowerController.from_plug",
            side_effect=RuntimeError("bad plug"),
        ):
            result = _run_recovery_composite(
                "test-sbc-1", "enter_recovery", lambda *a, **kw: None
            )
        assert result == "Error: enter_recovery failed: bad plug"

    def test_assign_plug_index_below_one_reports_the_index(self, claims_env):
        from labctl.mcp_server import assign_power_plug

        result = assign_power_plug("test-sbc-1", "tasmota", "10.0.0.5", index=0)
        assert result == "Error: Plug index must be 1 or more, got 0"

    def test_unauthenticated_caller_is_operator(self):
        from labctl.mcp_server import _caller_is_operator

        assert _caller_is_operator() is True

    def test_verifier_puts_role_in_scopes(self):
        import anyio

        from labctl.core.config import AuthConfig, Config, UserConfig
        from labctl.mcp_server import _ApiKeyVerifier

        config = Config()
        config.auth = AuthConfig(
            enabled=True,
            users=[UserConfig(username="bot", api_key="k" * 20, role="agent")],
        )
        with patch("labctl.mcp_server._fresh_config", return_value=config):
            token = anyio.run(_ApiKeyVerifier().verify_token, "k" * 20)
        assert token.client_id == "bot"
        assert token.scopes == ["agent"]


class TestMcpClaimOwners:
    def test_same_user_other_session_acts_and_releases(self, claims_env):
        """A claim from the user's previous server process (or other
        session) is still theirs."""
        from labctl.mcp_server import power_on, release_sbc

        _hold(claims_env, session_id="mcp-http:42-1:alice")
        with (
            patch("labctl.mcp_server._authenticated_user", return_value="alice"),
            patch("labctl.power.base.PowerController.from_plug") as power,
        ):
            power.return_value.power_on.return_value = True
            assert "Power ON" in power_on("test-sbc-1")
            assert json.loads(release_sbc("test-sbc-1"))["status"] == "released"

    def test_reclaiming_own_claim_reports_it(self, claims_env):
        from labctl.mcp_server import claim_sbc

        _hold(claims_env, session_id="mcp-http:42-1:alice")
        with patch("labctl.mcp_server._authenticated_user", return_value="alice"):
            result = json.loads(claim_sbc("test-sbc-1", reason="again"))
        assert result["status"] == "already_claimed"

    def test_reclaiming_own_claim_renews_it(self, claims_env):
        from labctl.mcp_server import claim_sbc

        _hold(claims_env, session_id="mcp-http:42-1:alice")
        with patch("labctl.mcp_server._authenticated_user", return_value="alice"):
            claim_sbc("test-sbc-1", duration_minutes=60, reason="again")
        assert claims_env.get_active_claim("test-sbc-1").duration_seconds == 3600

    def test_reclaiming_own_claim_in_grace_period(self, claims_env):
        from labctl.mcp_server import claim_sbc

        _hold(claims_env, session_id="mcp-http:42-1:alice")
        claims_env.db.execute_modify(
            "UPDATE claims SET expires_at = ?",
            (claims_env._fmt_ts(datetime.now(timezone.utc) - timedelta(seconds=5)),),
        )
        with patch("labctl.mcp_server._authenticated_user", return_value="alice"):
            result = json.loads(claim_sbc("test-sbc-1", reason="again"))
        assert result["status"] == "claimed"
        assert claims_env.get_active_claim("test-sbc-1").owner == "alice"

    def test_expired_claim_in_grace_reported_as_such(self, claims_env):
        from labctl.mcp_server import claim_sbc

        _hold(claims_env, session_id="mcp-http:42-1:alice")
        claims_env.db.execute_modify(
            "UPDATE claims SET expires_at = ?",
            (claims_env._fmt_ts(datetime.now(timezone.utc) - timedelta(seconds=5)),),
        )
        with patch("labctl.mcp_server._authenticated_user", return_value="bob"):
            result = json.loads(claim_sbc("test-sbc-1", reason="mine"))
        assert result["error"] == "sbc_claimed"
        assert "grace period" in result["message"]
        assert not any("release" in h for h in result["hints"])

    def test_claimant_can_remove_its_board(self, claims_env):
        from labctl.mcp_server import remove_sbc

        _hold(claims_env)
        with patch("labctl.mcp_server._authenticated_user", return_value="alice"):
            assert "Removed SBC" in remove_sbc("test-sbc-1")

    def test_claimant_removal_records_the_release(self, claims_env):
        from labctl.mcp_server import remove_sbc

        _hold(claims_env)
        with (
            patch("labctl.mcp_server._authenticated_user", return_value="alice"),
            patch.object(
                claims_env, "release_claim", wraps=claims_env.release_claim
            ) as release,
        ):
            remove_sbc("test-sbc-1")
        release.assert_called_once()

    def test_serial_capture_refused_under_others_claim(self, claims_env):
        from labctl.mcp_server import serial_capture

        _hold(claims_env)
        with (
            patch("labctl.mcp_server._authenticated_user", return_value="bob"),
            patch("labctl.serial.capture.capture_serial_output") as capture,
        ):
            result = json.loads(serial_capture("test-sbc-1", timeout=1))
        assert result["error"] == "sbc_claimed"
        capture.assert_not_called()

    def test_reclaim_when_own_claim_lapses_mid_call(self, claims_env):
        from labctl.mcp_server import claim_sbc

        _hold(claims_env, session_id="mcp-http:42-1:alice")
        real = claims_env.renew_claim

        def lapse_then_renew(*a, **kw):
            claims_env.db.execute_modify(
                "UPDATE claims SET released_at = CURRENT_TIMESTAMP"
            )
            return real(*a, **kw)

        with (
            patch("labctl.mcp_server._authenticated_user", return_value="alice"),
            patch.object(claims_env, "renew_claim", side_effect=lapse_then_renew),
        ):
            result = json.loads(claim_sbc("test-sbc-1", reason="again"))
        assert result["status"] == "claimed"

    def test_other_user_cannot_remove_claimed_board(self, claims_env):
        from labctl.mcp_server import remove_sbc

        _hold(claims_env)
        with patch("labctl.mcp_server._authenticated_user", return_value="bob"):
            result = json.loads(remove_sbc("test-sbc-1"))
        assert result["error"] == "sbc_claimed"

    def test_release_from_other_session_names_the_releaser(self, claims_env):
        from labctl.mcp_server import release_sbc

        _hold(claims_env, session_id="mcp-http:42-1:alice")
        with (
            patch("labctl.mcp_server._authenticated_user", return_value="alice"),
            patch("labctl.mcp_server._get_agent_name", return_value="agent-beta"),
        ):
            release_sbc("test-sbc-1")
        assert claims_env.list_claim_history("test-sbc-1")[0].released_by == (
            "agent-beta"
        )

    def test_claim_records_owner(self, claims_env):
        from labctl.mcp_server import claim_sbc

        with patch("labctl.mcp_server._authenticated_user", return_value="alice"):
            claim_sbc("test-sbc-1", reason="mine")
        assert claims_env.get_active_claim("test-sbc-1").owner == "alice"

    def test_stdio_claim_has_no_owner(self, claims_env):
        from labctl.mcp_server import claim_sbc

        claim_sbc("test-sbc-1", reason="mine")
        assert claims_env.get_active_claim("test-sbc-1").owner is None


class TestMcpRequireClaim:
    def test_mutating_tool_needs_a_claim(self, claims_env):
        import labctl.mcp_server as srv

        srv._get_config().claims.require_claim = True
        with patch("labctl.power.base.PowerController.from_plug") as power:
            result = json.loads(srv.power_on("test-sbc-1"))
        assert result["error"] == "claim_required"
        power.assert_not_called()

    def test_claimant_proceeds(self, claims_env):
        import labctl.mcp_server as srv

        srv._get_config().claims.require_claim = True
        srv.claim_sbc("test-sbc-1", reason="mine")
        with patch("labctl.power.base.PowerController.from_plug") as power:
            power.return_value.power_on.return_value = True
            assert "Power ON" in srv.power_on("test-sbc-1")

    def test_read_tools_unaffected(self, claims_env):
        import labctl.mcp_server as srv

        srv._get_config().claims.require_claim = True
        assert json.loads(srv.get_claim("test-sbc-1"))["claimed"] is False

    def test_off_when_claims_disabled(self, claims_env):
        import labctl.mcp_server as srv

        srv._get_config().claims.require_claim = True
        srv._get_config().claims.enabled = False
        with patch("labctl.power.base.PowerController.from_plug") as power:
            power.return_value.power_on.return_value = True
            assert "Power ON" in srv.power_on("test-sbc-1")


class TestMcpTransportLabels:
    def test_http_sessions_are_labelled_mcp_http(self, monkeypatch):
        import labctl.mcp_server as srv

        monkeypatch.setattr(srv, "_SESSION_ID", srv._SESSION_ID)
        monkeypatch.setattr(srv, "_SESSION_KIND", srv._SESSION_KIND)
        srv._set_transport("http")
        assert srv._SESSION_KIND == "mcp-http"
        assert srv._SESSION_ID.startswith("mcp-http:")
        srv._set_transport("stdio")
        assert srv._SESSION_ID.startswith("mcp-stdio:")


class TestHttpBind:
    """Before uvicorn binds, the HTTP server waits for a port that is in use
    (binding it as asyncio's create_server would for uvicorn): seen once on
    a deploy, still in use ~1 s after the old server had exited."""

    @staticmethod
    def _unavailable(*hosts):
        """socket.bind failing with EADDRNOTAVAIL for ``hosts`` (whatever
        net.ipv4.ip_nonlocal_bind says)."""
        import errno
        import socket

        real = socket.socket.bind

        def bind(self, addr):
            if addr[0] in hosts:
                raise OSError(errno.EADDRNOTAVAIL, "Cannot assign address")
            return real(self, addr)

        return patch("socket.socket.bind", bind)

    @staticmethod
    def _held_port():
        import socket

        holder = socket.socket()
        holder.bind(("127.0.0.1", 0))
        holder.listen()
        return holder, holder.getsockname()[1]

    @staticmethod
    def _close(sockets):
        for sock in sockets:
            sock.close()

    def test_binds_once_the_port_is_free(self, capsys):
        from labctl.mcp_server import _bind_sockets

        holder, port = self._held_port()
        sleeps = []

        def sleep(seconds):
            sleeps.append(seconds)
            holder.close()  # the old server finishes exiting

        sockets = _bind_sockets("127.0.0.1", port, sleep=sleep)
        try:
            assert [s.getsockname() for s in sockets] == [("127.0.0.1", port)]
        finally:
            self._close(sockets)
        assert sleeps == [0.5]
        out = capsys.readouterr().out
        assert f"MCP server: 127.0.0.1:{port} is in use; retrying" in out
        assert "MCP HTTP:" not in out  # update.sh's auth-mode lines

    def test_still_in_use_at_the_deadline_raises(self):
        import errno

        from labctl.mcp_server import _bind_sockets

        holder, port = self._held_port()
        now = [0.0]

        def sleep(seconds):
            now[0] += seconds

        try:
            with pytest.raises(OSError) as e:
                _bind_sockets(
                    "127.0.0.1",
                    port,
                    retry_seconds=3,
                    sleep=sleep,
                    clock=lambda: now[0],
                )
        finally:
            holder.close()
        assert e.value.errno == errno.EADDRINUSE
        assert now[0] == 3.0

    def test_other_errors_are_not_retried(self):
        import errno

        from labctl.mcp_server import _bind_sockets

        sleeps = []
        with (
            patch("socket.socket.bind", side_effect=OSError(errno.EACCES, "no")),
            pytest.raises(PermissionError),
        ):
            _bind_sockets("127.0.0.1", 80, sleep=sleeps.append)
        assert sleeps == []

    @staticmethod
    def _asyncio_addresses(host, port):
        """What asyncio's create_server (uvicorn's own host/port path)
        listens on for ``host``:``port``."""
        import asyncio

        async def bound():
            server = await asyncio.get_running_loop().create_server(
                asyncio.Protocol, host=host or None, port=port
            )
            names = {sock.getsockname()[:2] for sock in server.sockets}
            server.close()
            await server.wait_closed()
            return names

        return asyncio.run(bound())

    @pytest.mark.parametrize("host", ["localhost", "", "127.0.0.1"])
    def test_binds_what_asyncio_would(self, host):
        from labctl.mcp_server import _bind_sockets

        holder, port = self._held_port()
        holder.close()
        expected = self._asyncio_addresses(host, port)
        sockets = _bind_sockets(host, port)
        try:
            assert {s.getsockname()[:2] for s in sockets} == expected
        finally:
            self._close(sockets)

    def test_addresses_this_host_cannot_use_are_skipped(self):
        """As asyncio does: a family it can't create a socket for, or an
        address it can't bind (EADDRNOTAVAIL: e.g. IPv6 disabled)."""
        import socket

        from labctl.mcp_server import _bind_sockets

        holder, port = self._held_port()
        holder.close()
        real = socket.getaddrinfo
        unusable = [
            # not an address of this host: EADDRNOTAVAIL
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.1", port)),
            # no stream sockets in this family
            (socket.AF_PACKET, socket.SOCK_STREAM, 0, "", ("lo", 0)),
        ]
        with (
            patch(
                "socket.getaddrinfo",
                side_effect=lambda *a, **k: real(*a, **k) + unusable,
            ),
            self._unavailable("192.0.2.1"),
        ):
            sockets = _bind_sockets("127.0.0.1", port)
        try:
            assert [s.getsockname() for s in sockets] == [("127.0.0.1", port)]
        finally:
            self._close(sockets)

    def test_no_usable_address_raises(self):
        from labctl.mcp_server import _bind_sockets

        with (
            self._unavailable("192.0.2.1"),
            pytest.raises(OSError, match="could not bind on any address"),
        ):
            _bind_sockets("192.0.2.1", 8080)  # TEST-NET-1

    def test_ipv6_sockets_are_v6_only(self):
        """ "::" serves IPv6 only, as with asyncio (a specific address such
        as ::1 is v6-only anyway)."""
        import socket

        from labctl.mcp_server import _bind_sockets

        try:
            sockets = _bind_sockets("::", 0)
        except OSError as e:
            pytest.skip(f"no IPv6 here: {e}")
        try:
            (sock,) = sockets
            assert sock.getsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY) == 1
        finally:
            self._close(sockets)

    def test_empty_host_is_every_interface(self):
        import socket

        from labctl.mcp_server import _bind_sockets

        holder, port = self._held_port()
        holder.close()
        try:
            sockets = _bind_sockets("", port)
        except OSError as e:
            pytest.skip(f"can't bind the wildcard addresses here: {e}")
        expected = {
            info[4][:2]
            for info in socket.getaddrinfo(
                None, port, type=socket.SOCK_STREAM, flags=socket.AI_PASSIVE
            )
        }
        try:
            assert {s.getsockname()[:2] for s in sockets} == expected
            assert ("0.0.0.0", port) in expected
        finally:
            self._close(sockets)

    def test_partly_bound_set_is_closed_before_retrying(self):
        """The second address is in use: the first one's socket is closed
        before the retry (else it would keep its own port busy)."""
        import socket

        from labctl.mcp_server import _bind_sockets

        holder, port = self._held_port()
        holder.close()
        holder = socket.socket()
        holder.bind(("127.0.0.2", port))
        holder.listen()
        two = [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.2", port)),
        ]
        sleeps = []

        def sleep(seconds):
            sleeps.append(seconds)
            holder.close()

        with patch("socket.getaddrinfo", return_value=two):
            sockets = _bind_sockets("lab", port, sleep=sleep)
        try:
            assert sorted(s.getsockname() for s in sockets) == [
                ("127.0.0.1", port),
                ("127.0.0.2", port),
            ]
        finally:
            self._close(sockets)
        assert sleeps == [0.5]

    def test_serve_http_waits_then_lets_uvicorn_bind(self):
        """The app is built first, then the wait, then uvicorn binds as
        before (after the app's startup, with its own log line)."""
        from labctl import mcp_server

        order = []
        with (
            patch.object(
                mcp_server, "_wait_for_port", side_effect=lambda *a: order.append(a)
            ),
            patch.object(mcp_server, "_http_server") as server,
        ):
            server.side_effect = lambda *a: order.append("app") or server.return_value
            server.return_value.run.side_effect = lambda: order.append("run")
            mcp_server._serve_http("127.0.0.1", 8080, "security", None)
        assert order == ["app", ("127.0.0.1", 8080), "run"]
        server.assert_called_once_with("127.0.0.1", 8080, "security", None)
        server.return_value.run.assert_called_once_with()

    def test_probe_sockets_are_not_listening(self):
        """update.sh takes a listening socket of the unit as the server."""
        import socket

        from labctl.mcp_server import _bind_sockets

        sockets = _bind_sockets("127.0.0.1", 0)
        try:
            assert [
                s.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN) for s in sockets
            ] == [0]
        finally:
            self._close(sockets)

    def test_wait_for_port_closes_its_probe(self):
        from labctl import mcp_server

        probe = MagicMock()
        with patch.object(mcp_server, "_bind_sockets", return_value=[probe]):
            mcp_server._wait_for_port("127.0.0.1", 8080)
        probe.close.assert_called_once()

    def test_wait_for_port_exits_when_it_cannot_bind(self, capsys):
        from labctl import mcp_server

        with (
            patch.object(
                mcp_server, "_bind_sockets", side_effect=OSError(98, "in use")
            ),
            pytest.raises(SystemExit) as e,
        ):
            mcp_server._wait_for_port("127.0.0.1", 8080)
        assert e.value.code == 1
        assert "can't listen on 127.0.0.1:8080" in capsys.readouterr().err


class TestMcpCycleDelay:
    """The board's stored cycle delay is the default and minimum of every
    MCP power cycle, and an out-of-range stored one is refused before
    anything is switched or written (#41)."""

    @staticmethod
    def _store(manager, value):
        sbc = manager.get_sbc_by_name("test-sbc-1")
        manager.db.execute_modify(
            "UPDATE sbcs SET power_cycle_delay_seconds = ? WHERE id = ?",
            (value, sbc.id),
        )

    @pytest.fixture
    def power(self, mock_manager):
        ctrl = MagicMock()
        ctrl.power_off.return_value = True
        ctrl.power_on.return_value = True
        with patch("labctl.power.base.PowerController.from_plug", return_value=ctrl):
            yield ctrl

    def test_power_cycle_defaults_to_stored_delay(self, mock_manager, power):
        from labctl.mcp_server import power_cycle

        self._store(mock_manager, 7.0)
        with patch("labctl.actuators.runtime.time.sleep") as sleep:
            result = power_cycle(sbc_name="test-sbc-1")
        sleep.assert_called_once_with(7.0)
        assert "(delay: 7.0s)" in result

    def test_power_cycle_raises_delay_to_stored_minimum(self, mock_manager, power):
        from labctl.mcp_server import power_cycle

        self._store(mock_manager, 7.0)
        with patch("labctl.actuators.runtime.time.sleep") as sleep:
            result = power_cycle(sbc_name="test-sbc-1", delay=1.0)
        sleep.assert_called_once_with(7.0)
        assert "1.0s is below the SBC minimum of 7.0s, so it was raised" in result

    def test_power_cycle_default_without_stored_delay(self, mock_manager, power):
        from labctl.mcp_server import power_cycle

        with patch("labctl.actuators.runtime.time.sleep") as sleep:
            power_cycle(sbc_name="test-sbc-1")
        sleep.assert_called_once_with(3.0)

    @pytest.mark.parametrize("delay", [-1.0, float("nan"), 1e9])
    def test_power_cycle_bad_delay_refused(self, mock_manager, power, delay):
        from labctl.mcp_server import power_cycle

        result = power_cycle(sbc_name="test-sbc-1", delay=delay)
        assert result.startswith("Error: delay must be a number of seconds")
        power.power_off.assert_not_called()

    def test_power_cycle_refuses_out_of_range_stored_delay(self, mock_manager, power):
        from labctl.mcp_server import power_cycle

        self._store(mock_manager, 1e9)
        with patch("labctl.actuators.runtime.time.sleep") as sleep:
            result = power_cycle(sbc_name="test-sbc-1")
        assert "the cycle delay stored for 'test-sbc-1'" in result
        assert "labctl edit test-sbc-1 --cycle-delay -1" in result
        power.power_off.assert_not_called()
        sleep.assert_not_called()

    @pytest.mark.parametrize("tool", ["enter_recovery", "exit_recovery"])
    def test_recovery_refuses_out_of_range_stored_delay(
        self, mock_manager, power, tool
    ):
        from labctl import mcp_server

        self._store(mock_manager, 1e9)
        with (
            patch("labctl.mcp_server._check_claim", return_value=None),
            patch("labctl.actuators.runtime.time.sleep") as sleep,
        ):
            result = getattr(mcp_server, tool)(sbc_name="test-sbc-1")
        assert result.startswith(f"Error: {tool} refused: the cycle delay stored")
        power.power_off.assert_not_called()
        sleep.assert_not_called()

    def test_sdwire_update_reboot_refuses_bad_stored_delay(self, mock_manager, power):
        from labctl.mcp_server import sdwire_update

        self._store(mock_manager, 1e9)
        ctrl = MagicMock()
        with patch("labctl.sdwire.SDWireController", return_value=ctrl):
            result = sdwire_update(
                sbc_name="test-sbc-1", partition=1, deletes=["x"], reboot=True
            )
        assert "the cycle delay stored for 'test-sbc-1'" in result
        assert result.endswith("Nothing changed.")
        power.power_off.assert_not_called()
        ctrl.switch_to_host.assert_not_called()

    def test_sdwire_update_reboot_waits_stored_delay(self, mock_manager, power):
        from labctl.mcp_server import sdwire_update

        self._store(mock_manager, 6.0)
        ctrl = MagicMock()
        ctrl.update_files.return_value = {"copied": [], "renamed": [], "deleted": ["x"]}
        with (
            patch("labctl.sdwire.SDWireController", return_value=ctrl),
            patch("labctl.actuators.runtime.power_cycle_with_bindings") as cycle,
            patch("time.sleep"),
        ):
            cycle.return_value = True
            sdwire_update(
                sbc_name="test-sbc-1", partition=1, deletes=["x"], reboot=True
            )
        assert cycle.call_args.args[3].seconds == 6.0

    def test_boot_test_refuses_bad_stored_delay(self, mock_manager, power):
        from labctl.mcp_server import boot_test

        self._store(mock_manager, 1e9)
        with patch("labctl.serial.boot_test.run_boot_test") as run:
            result = boot_test(sbc_name="test-sbc-1", expect_pattern="ok", runs=1)
        assert "the cycle delay stored for 'test-sbc-1'" in result
        assert result.endswith("Nothing changed.")
        run.assert_not_called()

    def test_boot_test_cycles_wait_stored_delay(self, mock_manager, power):
        from labctl.mcp_server import boot_test
        from labctl.serial.boot_test import BootTestResult

        self._store(mock_manager, 9.0)

        def fake_run(**kwargs):
            kwargs["power_cycle_fn"]()
            return BootTestResult(
                sbc_name="test-sbc-1",
                expect_pattern="ok",
                total_runs=1,
                timeout_per_run=1.0,
            )

        with (
            patch("labctl.serial.boot_test.run_boot_test", side_effect=fake_run),
            patch("labctl.actuators.runtime.power_cycle_with_bindings") as cycle,
        ):
            boot_test(sbc_name="test-sbc-1", expect_pattern="ok", runs=1)
        assert cycle.call_args.args[3].seconds == 9.0


@pytest.mark.confirmation
class TestMcpCycleDelayConfirmation:
    """Confirmations of power-cycling tools show the delay they'll wait."""

    @pytest.fixture
    def confirm(self, mock_manager):
        from labctl.core.config import Config

        with (
            patch("labctl.mcp_server._get_config", return_value=Config()),
            patch("labctl.power.base.PowerController.from_plug") as from_plug,
        ):
            yield from_plug.return_value

    def test_power_cycle_plan_shows_effective_delay(self, mock_manager, confirm):
        from labctl.mcp_server import power_cycle

        TestMcpCycleDelay._store(mock_manager, 5.0)
        plan = json.loads(power_cycle(sbc_name="test-sbc-1", delay=1.0))
        assert plan["status"] == "confirmation_required"
        assert plan["will_do"] == {
            "cycle_delay_seconds": 5.0,
            "cycle_delay_source": "SBC minimum",
        }
        confirm.power_off.assert_not_called()

    def test_plan_refuses_out_of_range_stored_delay(self, mock_manager, confirm):
        from labctl.mcp_server import enter_recovery

        TestMcpCycleDelay._store(mock_manager, 1e9)
        result = enter_recovery(sbc_name="test-sbc-1")
        assert result.startswith("Error: the cycle delay stored for 'test-sbc-1'")
        assert "confirm_token" not in result

    def test_sdwire_update_without_reboot_has_no_delay(self, mock_manager, confirm):
        from labctl.mcp_server import sdwire_update

        TestMcpCycleDelay._store(mock_manager, 1e9)
        plan = json.loads(
            sdwire_update(sbc_name="test-sbc-1", partition=1, deletes=["x"])
        )
        assert plan["status"] == "confirmation_required"
        assert plan["will_do"] == {
            "power_off": "switch test-sbc-1 off before taking its card"
        }

    def test_boot_test_plan_shows_stored_delay(self, mock_manager, confirm):
        from labctl.mcp_server import boot_test

        TestMcpCycleDelay._store(mock_manager, 4.0)
        plan = json.loads(boot_test(sbc_name="test-sbc-1", expect_pattern="ok"))
        assert plan["will_do"] == {
            "cycle_delay_seconds": 4.0,
            "cycle_delay_source": "SBC minimum",
        }


class TestMcpRemoveSerialDeviceClaims:
    """remove_serial_device is claim-checked like CLI `serial remove`:
    any path that reaches the adapter counts (#41 review)."""

    @pytest.fixture
    def unlinked(self, claims_env, monkeypatch):
        """test-sbc-2's console is /dev/ttyUSB9, the node behind
        /dev/lab/port-9, so it isn't linked to the registration."""
        import os

        claims_env.create_serial_device("port-9", "1-1.9")
        claims_env.assign_serial_port(
            claims_env.get_sbc_by_name("test-sbc-2").id,
            PortType.CONSOLE,
            "/dev/ttyUSB9",
            4009,
        )
        real = os.path.realpath
        nodes = {"/dev/lab/port-9": "/dev/ttyUSB9", "/dev/ttyUSB9": "/dev/ttyUSB9"}
        monkeypatch.setattr(
            "labctl.core.manager.os.path.realpath", lambda p: nodes.get(p) or real(p)
        )
        return claims_env

    def _claim_by_other(self, manager):
        manager.claim_sbc(
            sbc_name="test-sbc-2",
            agent_name="other",
            session_id="other-session",
            session_kind="cli",
            duration_seconds=600,
            reason="holding",
        )

    def test_refused_under_another_users_claim(self, unlinked):
        from labctl.mcp_server import remove_serial_device

        self._claim_by_other(unlinked)
        data = json.loads(remove_serial_device(name="port-9"))
        assert data["error"] == "sbc_claimed"
        assert data["claim"]["sbc_name"] == "test-sbc-2"
        assert unlinked.get_serial_device_by_name("port-9") is not None

    def test_allowed_for_the_claimant(self, unlinked):
        from labctl.mcp_server import claim_sbc, remove_serial_device

        claim_sbc(sbc_name="test-sbc-2", reason="mine")
        assert remove_serial_device(name="port-9") == "Removed serial device: port-9"

    def test_unclaimed_adapter_removed(self, unlinked):
        from labctl.mcp_server import remove_serial_device

        assert remove_serial_device(name="port-9") == "Removed serial device: port-9"


@pytest.mark.confirmation
class TestConfirmationBindsPlan:
    """A token is bound to its plan: a stored cycle delay changed between
    the plan and the confirmation refuses the call (#41 review)."""

    @pytest.fixture
    def env(self, mock_manager):
        from labctl.core.config import Config

        power = MagicMock()
        power.power_off.return_value = True
        power.power_on.return_value = True
        with (
            patch("labctl.mcp_server._get_config", return_value=Config()),
            patch("labctl.power.base.PowerController.from_plug", return_value=power),
            patch("labctl.actuators.runtime.time.sleep") as sleep,
        ):
            yield power, sleep

    def test_changed_stored_delay_refuses_the_confirmation(self, mock_manager, env):
        from labctl.mcp_server import power_cycle

        power, sleep = env
        TestMcpCycleDelay._store(mock_manager, 5.0)
        plan = json.loads(power_cycle(sbc_name="test-sbc-1"))
        assert plan["will_do"] == {
            "cycle_delay_seconds": 5.0,
            "cycle_delay_source": "SBC minimum",
        }

        TestMcpCycleDelay._store(mock_manager, 600.0)
        result = json.loads(
            power_cycle(sbc_name="test-sbc-1", confirm_token=plan["confirm_token"])
        )
        assert result["status"] == "confirmation_failed"
        assert "the plan changed" in result["error"]
        assert '"cycle_delay_seconds": 600.0' in result["error"]
        assert "new plan" in result["message"]
        power.power_off.assert_not_called()
        sleep.assert_not_called()

    def test_unchanged_plan_is_confirmed(self, mock_manager, env):
        from labctl.mcp_server import power_cycle

        power, sleep = env
        TestMcpCycleDelay._store(mock_manager, 5.0)
        plan = json.loads(power_cycle(sbc_name="test-sbc-1"))
        result = power_cycle(sbc_name="test-sbc-1", confirm_token=plan["confirm_token"])
        assert result.startswith("Power cycled: test-sbc-1 (delay: 5.0s)")
        sleep.assert_called_once_with(5.0)


class TestMcpReadHintAndClaimOrder:
    """#41 review 2: the read tools' no-plug hint, and claims before the
    cycle-delay plan."""

    def test_no_plug_read_hint_names_force(self, mock_manager):
        from labctl.mcp_server import _sdwire_read_power_refusal

        sbc = MagicMock()
        sbc.power_plug = None
        data = json.loads(_sdwire_read_power_refusal("b", sbc))
        assert data["error"] == "power_unknown"
        assert "sdwire_to_host(force=true)" in data["message"]
        assert "made sure the board is off" in data["message"]

    @pytest.mark.confirmation
    @pytest.mark.parametrize("tool", ["power_cycle", "enter_recovery", "boot_test"])
    def test_claimed_board_refused_before_the_plan(self, claims_env, tool):
        """A bad stored delay would refuse the plan too; the claim wins."""
        from labctl import mcp_server

        TestMcpCycleDelay._store(claims_env, 1e9)
        claims_env.claim_sbc(
            sbc_name="test-sbc-1",
            agent_name="other",
            session_id="other-session",
            session_kind="cli",
            duration_seconds=600,
            reason="holding",
        )
        kwargs = {"sbc_name": "test-sbc-1"}
        if tool == "boot_test":
            kwargs["expect_pattern"] = "ok"
        data = json.loads(getattr(mcp_server, tool)(**kwargs))
        assert data["error"] == "sbc_claimed"
        assert "confirm_token" not in data


class TestMcpRound3:
    """#41 review 3: board names keep their case in read refusals, and
    results name the board an outlet-wide minimum came from."""

    def test_read_refusal_keeps_board_name_case(self, mock_manager):
        from labctl.mcp_server import _sdwire_read_power_refusal

        sbc = MagicMock()
        sbc.power_plug = None
        data = json.loads(_sdwire_read_power_refusal("pi-5-lower", sbc))
        assert data["message"].startswith("pi-5-lower has no power plug")

    def test_read_refusal_capitalises_generic_text(self, mock_manager):
        from labctl.mcp_server import _sdwire_read_power_refusal

        sbc = MagicMock()
        with patch(
            "labctl.power.PowerController.from_plug", side_effect=RuntimeError("x")
        ):
            data = json.loads(_sdwire_read_power_refusal("pi-5-lower", sbc))
        assert data["message"].startswith(
            "Could not read the power state of pi-5-lower: x."
        )

    @pytest.fixture
    def sharer(self, mock_manager):
        from labctl.core.models import PlugType

        other = mock_manager.get_sbc_by_name("test-sbc-2")
        mock_manager.assign_power_plug(other.id, PlugType.TASMOTA, "192.168.1.200")
        mock_manager.db.execute_modify(
            "UPDATE sbcs SET power_cycle_delay_seconds = 12 WHERE name = 'test-sbc-2'"
        )
        return other

    @pytest.fixture
    def power(self, mock_manager):
        ctrl = MagicMock()
        ctrl.power_off.return_value = True
        ctrl.power_on.return_value = True
        with (
            patch("labctl.power.base.PowerController.from_plug", return_value=ctrl),
            patch("labctl.actuators.runtime.time.sleep") as sleep,
        ):
            yield sleep

    def test_power_cycle_names_the_sharer(self, mock_manager, sharer, power):
        from labctl.mcp_server import power_cycle

        result = power_cycle(sbc_name="test-sbc-1", delay=4.0)
        assert result.startswith("Power cycled: test-sbc-1 (delay: 12.0s); 4.0s is ")
        assert "minimum of 'test-sbc-2' (on the same outlet) of 12.0s" in result
        power.assert_called_once_with(12.0)

    def test_recovery_names_the_sharer(self, mock_manager, sharer, power):
        from labctl import mcp_server

        with (
            patch("labctl.mcp_server._check_claim", return_value=None),
            patch("labctl.actuators.runtime.enter_recovery") as fn,
        ):
            result = mcp_server.enter_recovery(sbc_name="test-sbc-1")
        assert result == (
            "OK: enter_recovery test-sbc-1 (waited 12.0s: the minimum of "
            "'test-sbc-2' (on the same outlet))"
        )
        assert fn.call_args.kwargs["delay_s"].seconds == 12.0


class TestMcpPowerCycleNamesOutletSource:
    """The result names the board an outlet-wide minimum came from even
    when no delay was requested (#41 review 5)."""

    def test_unrequested_delay_from_a_sharer(self, mock_manager):
        from labctl.core.models import PlugType
        from labctl.mcp_server import power_cycle

        other = mock_manager.get_sbc_by_name("test-sbc-2")
        mock_manager.assign_power_plug(other.id, PlugType.TASMOTA, "192.168.1.200")
        mock_manager.db.execute_modify(
            "UPDATE sbcs SET power_cycle_delay_seconds = 12 WHERE name = 'test-sbc-2'"
        )
        ctrl = MagicMock()
        ctrl.power_off.return_value = True
        ctrl.power_on.return_value = True
        with (
            patch("labctl.power.base.PowerController.from_plug", return_value=ctrl),
            patch("labctl.actuators.runtime.time.sleep"),
        ):
            result = power_cycle(sbc_name="test-sbc-1")
        assert result.startswith(
            "Power cycled: test-sbc-1 (delay: 12.0s); the minimum of 'test-sbc-2' "
            "(on the same outlet)"
        )

    def test_own_delay_not_annotated(self, mock_manager):
        from labctl.mcp_server import power_cycle

        ctrl = MagicMock()
        ctrl.power_off.return_value = True
        ctrl.power_on.return_value = True
        with (
            patch("labctl.power.base.PowerController.from_plug", return_value=ctrl),
            patch("labctl.actuators.runtime.time.sleep"),
        ):
            result = power_cycle(sbc_name="test-sbc-1")
        assert result.splitlines()[0] == "Power cycled: test-sbc-1 (delay: 3.0s)"


class TestMcpActivityAgent:
    """MCP events name the agent, not only its session ID (#57)."""

    @staticmethod
    def _events(manager):
        return [
            dict(r) for r in manager.db.execute("SELECT * FROM audit_log ORDER BY id")
        ]

    def test_claim_and_later_calls_carry_the_name(self, claims_env):
        from labctl import mcp_server

        with patch("labctl.mcp_server._AGENT_NAME", None):
            mcp_server.claim_sbc(sbc_name="test-sbc-1", agent_name="fw-bot")
            mcp_server.add_sbc(name="new-board")
        events = self._events(claims_env)
        claim = [e for e in events if e["action"] == "claim"][-1]
        create = [e for e in events if e["action"] == "create"][-1]
        assert claim["agent"] == "fw-bot"
        assert claim["actor"] == "test-session-1"
        assert create["agent"] == "fw-bot"

    def test_unnamed_session_has_no_agent(self, claims_env):
        from labctl import mcp_server

        with patch("labctl.mcp_server._AGENT_NAME", None):
            mcp_server.add_sbc(name="new-board")
        create = [e for e in self._events(claims_env) if e["action"] == "create"]
        assert create[-1]["agent"] is None
        assert create[-1]["source"] == "mcp"

    def test_authenticated_user_without_a_name_has_no_agent(self, claims_env):
        """The username is in the session ID already; agent is only a name
        the agent gave."""
        from labctl import mcp_server

        with (
            patch("labctl.mcp_server._SESSION_KIND", "mcp-http"),
            patch("labctl.mcp_server._authenticated_user", return_value="alice"),
            patch.dict("labctl.mcp_server._USER_AGENT_NAMES", clear=True),
        ):
            mcp_server.add_sbc(name="new-board")
        create = [e for e in self._events(claims_env) if e["action"] == "create"]
        assert create[-1]["agent"] is None
        assert create[-1]["actor"].endswith(":alice")

    def test_unauthenticated_http_name_only_on_its_call(self, claims_env):
        from labctl import mcp_server

        with (
            patch("labctl.mcp_server._AGENT_NAME", None),
            patch("labctl.mcp_server._SESSION_KIND", "mcp-http"),
            patch("labctl.mcp_server._authenticated_user", return_value=None),
        ):
            mcp_server.claim_sbc(sbc_name="test-sbc-1", agent_name="client-a")
            mcp_server.add_sbc(name="new-board")
        events = self._events(claims_env)
        assert [e for e in events if e["action"] == "claim"][-1]["agent"] == "client-a"
        assert [e for e in events if e["action"] == "create"][-1]["agent"] is None


# ---------------------------------------------------------------------------
# Large SD card files: sdwire_cat limit and ranges, sdwire_hash (#78)
# ---------------------------------------------------------------------------


class TestSdwireLargeFiles:
    @pytest.fixture
    def env(self, board_off):
        """A board on the DUT side whose plug reports OFF.

        Yields (ctrl, claim_check, set_config): ``ctrl`` is the mocked
        SDWireController, ``set_config(dict)`` replaces the config.
        """
        from labctl.core.config import Config

        manager = MagicMock()
        sbc = MagicMock()
        sbc.sdwire.serial_number = "bdgrd_sdwirec_001"
        sbc.sdwire.device_type = "sdwirec"
        manager.get_sbc_by_name.return_value = sbc
        manager.get_active_claim.return_value = None
        ctrl = MagicMock()
        ctrl.card_on_host.return_value = False  # card on DUT side
        claim_check = MagicMock(return_value=None)
        config = {"value": Config.from_dict({})}
        self.keepalive = MagicMock()

        with (
            patch("labctl.mcp_server._get_manager", return_value=manager),
            patch("labctl.mcp_server._check_claim", claim_check),
            patch("labctl.mcp_server._claim_keepalive", self.keepalive),
            patch("labctl.mcp_server._get_config", lambda: config["value"]),
            patch("labctl.sdwire.SDWireController", return_value=ctrl),
            patch("time.sleep"),
        ):
            yield ctrl, claim_check, (
                lambda d: config.update(value=Config.from_dict(d))
            )

    def _cat(self, **kwargs):
        from labctl.mcp_server import sdwire_cat

        return json.loads(sdwire_cat("test-sbc-1", partition=1, **kwargs))

    def _hash(self, **kwargs):
        from labctl.mcp_server import sdwire_hash

        return json.loads(sdwire_hash("test-sbc-1", partition=1, **kwargs))

    def test_max_bytes_over_limit_lowered_for_a_small_file(self, env):
        # A generous max_bytes is a ceiling: a small file still reads
        # (#79 review 4).
        ctrl, _, _ = env
        ctrl.read_file.return_value = {"content": "x=1", "encoding": "text"}

        result = self._cat(path="/config.txt", max_bytes=10 * 1024 * 1024)

        assert result["content"] == "x=1"
        assert ctrl.read_file.call_args.kwargs["max_bytes"] == 3 * 1024 * 1024

    def test_length_over_limit_refused_before_switching(self, env):
        ctrl, _, _ = env

        result = self._cat(
            path="/files.lfs", max_bytes=8 << 20, offset=0, length=4 << 20
        )

        assert result["error"] == "size_limit_exceeded"
        assert result["max_read_bytes"] == 3 << 20
        assert "Read at most 3145728 bytes" in result["suggestion"]
        ctrl.switch_to_host.assert_not_called()
        ctrl.read_file.assert_not_called()

    @pytest.mark.parametrize(
        "encoding, cap", [("text", 3 << 20), ("base64", 3 << 20), ("hex", 2 << 20)]
    )
    def test_limit_counts_encoded_content(self, env, encoding, cap):
        # 4 MiB of hex would be 8 MiB in the result (#79 review).
        ctrl, _, _ = env
        ctrl.read_file.return_value = {"content": "", "encoding": encoding}

        self._cat(path="/f", encoding=encoding, max_bytes=cap + 1)
        lowered = ctrl.read_file.call_args.kwargs["max_bytes"]
        self._cat(path="/f", encoding=encoding, max_bytes=cap)
        kept = ctrl.read_file.call_args.kwargs["max_bytes"]

        assert lowered == cap
        assert kept == cap

    def test_limit_measured_as_sent(self, env):
        # 500,000 newlines: 1,000,000 bytes as the result's JSON (under
        # 1 MiB + slack), 1,500,000 once that string is escaped again in
        # the JSON-RPC message (#79 review 3).
        ctrl, _, set_config = env
        set_config({"mcp": {"max_read_mb": 1}})
        ctrl.read_file.return_value = {"content": "\n" * 500_000}

        result = self._cat(path="/f", max_bytes=500_000)

        assert result["error"] == "result_too_large"
        assert "as sent" in result["message"]

    def test_text_paging_hints_suggest_base64(self, env):
        # A part of a text file can end inside a UTF-8 character.
        text = self._cat(path="/f", length=8 << 20)
        b64 = self._cat(path="/f", length=8 << 20, encoding="base64")

        assert "encoding='base64'" in text["suggestion"]
        assert "UTF-8" in text["suggestion"]
        assert "UTF-8" not in b64["suggestion"]

    def test_text_size_error_suggests_base64_for_parts(self, env):
        from labctl.sdwire.controller import SDWireArgumentError

        ctrl, _, _ = env
        ctrl.read_file.side_effect = SDWireArgumentError(
            "size_limit_exceeded", "File exceeds max_bytes (10485760 > 1048576)"
        )

        result = self._cat(path="/big")

        assert result["error"] == "size_limit_exceeded"
        assert "UTF-8" in result["suggestion"]

    def test_text_that_escapes_past_limit_refused(self, env):
        ctrl, _, set_config = env
        set_config({"mcp": {"max_read_mb": 1}})
        # 512 KiB of control characters: each becomes \u00XX (6 bytes).
        ctrl.read_file.return_value = {"content": "\x01" * (512 * 1024)}

        result = self._cat(path="/f", max_bytes=512 * 1024)

        assert result["error"] == "result_too_large"
        assert "encoding='base64' (max_bytes up to 786432)" in result["suggestion"]
        ctrl.switch_to_dut.assert_called_once()

    @pytest.mark.parametrize("encoding, cap", [("hex", 524288), ("base64", 786432)])
    def test_default_max_bytes_fits_a_low_limit(self, env, encoding, cap):
        # With max_read_mb: 1, the 1 MiB default is over the hex and base64
        # limits: left out, it shrinks to them instead of refusing.
        ctrl, _, set_config = env
        set_config({"mcp": {"max_read_mb": 1}})
        ctrl.read_file.return_value = {"content": "AAEC", "encoding": encoding}

        result = self._cat(path="/f", encoding=encoding, offset=4096, length=3)

        assert "error" not in result
        assert ctrl.read_file.call_args.kwargs["max_bytes"] == cap

    def test_ordinary_text_at_the_limit_fits(self, env):
        # Newlines cost 3 bytes as sent (escaped twice); 40-character lines
        # at the text limit stay within mcp.max_read_mb.
        ctrl, _, set_config = env
        set_config({"mcp": {"max_read_mb": 1}})
        text = ("a" * 39 + "\n") * (786432 // 40)
        ctrl.read_file.return_value = {"content": text, "encoding": "text"}

        result = self._cat(path="/log", max_bytes=786432)

        assert result["content"] == text

    def test_limit_follows_config(self, env):
        ctrl, _, set_config = env
        set_config({"mcp": {"max_read_mb": 1}})
        ctrl.read_file.return_value = {"content": "x", "encoding": "text"}

        result = self._cat(path="/f", max_bytes=1 << 20)

        assert result["content"] == "x"
        # Lowered to 3/4 MiB, the text limit for max_read_mb: 1.
        assert ctrl.read_file.call_args.kwargs["max_bytes"] == 786432

    def test_offset_and_length_forwarded(self, env):
        ctrl, _, _ = env
        ctrl.read_file.return_value = {
            "content": "AAEC",
            "encoding": "base64",
            "size": 8388608,
            "offset": 4096,
            "bytes_read": 3,
            "truncated": True,
        }

        result = self._cat(path="/f", encoding="base64", offset=4096, length=3)

        ctrl.read_file.assert_called_once_with(
            partition=1,
            path="/f",
            max_bytes=1024 * 1024,
            encoding="base64",
            offset=4096,
            length=3,
        )
        assert result["truncated"] is True and result["size"] == 8388608
        ctrl.switch_to_dut.assert_called_once()

    @pytest.mark.parametrize(
        "kwargs, error",
        [
            ({"offset": -1}, "invalid_argument"),
            ({"length": -5}, "invalid_argument"),
            ({"encoding": "utf16"}, "invalid_argument"),
            ({"length": 2 * 1024 * 1024, "max_bytes": 1024}, "size_limit_exceeded"),
            ({"length": 8 * 1024 * 1024}, "size_limit_exceeded"),
        ],
    )
    def test_bad_arguments_refused_before_switching(self, env, kwargs, error):
        ctrl, _, _ = env

        result = self._cat(path="/f", **kwargs)

        assert result["error"] == error
        ctrl.switch_to_host.assert_not_called()

    def test_file_too_large_points_at_ranges_and_hash(self, env):
        from labctl.sdwire.controller import SDWireArgumentError

        ctrl, _, _ = env
        ctrl.read_file.side_effect = SDWireArgumentError(
            "size_limit_exceeded", "File exceeds max_bytes (8388608 > 1048576)"
        )

        result = self._cat(path="/files.lfs")

        assert result["error"] == "size_limit_exceeded"
        assert "max_bytes" in result["suggestion"]
        assert "offset" in result["suggestion"]
        assert "sdwire_hash" in result["suggestion"]
        ctrl.switch_to_dut.assert_called_once()

    def test_size_error_at_the_limit_does_not_say_raise_max_bytes(self, env):
        from labctl.sdwire.controller import SDWireArgumentError

        ctrl, _, _ = env
        ctrl.read_file.side_effect = SDWireArgumentError(
            "size_limit_exceeded", "File exceeds max_bytes (10485760 > 3145728)"
        )

        result = self._cat(path="/big", encoding="base64", max_bytes=3 << 20)

        assert "already this server's limit" in result["suggestion"]
        assert "Raise max_bytes" not in result["suggestion"]

    @pytest.mark.parametrize("tool", ["cat", "hash"])
    def test_card_reader_io_error_is_read_failed(self, env, tool):
        import errno

        ctrl, _, _ = env
        err = OSError(errno.EIO, "Input/output error")
        ctrl.read_file.side_effect = err
        ctrl.hash_file.side_effect = err

        result = getattr(self, "_" + tool)(path="/rootfs.img")

        assert result["error"] == "read_failed"
        assert "Input/output error" in result["message"]
        ctrl.switch_to_dut.assert_called_once()

    def test_length_alone_over_default_is_the_request(self, env):
        # A length over 1 MiB without max_bytes reads it (#79 review 5).
        ctrl, _, _ = env
        ctrl.read_file.return_value = {"content": "AAEC", "encoding": "base64"}

        result = self._cat(
            path="/f", encoding="base64", offset=0, length=2 * 1024 * 1024
        )

        assert "error" not in result
        assert ctrl.read_file.call_args.kwargs["max_bytes"] == 2 * 1024 * 1024

    def test_length_alone_over_limit_still_refused(self, env):
        ctrl, _, _ = env

        result = self._cat(path="/f", encoding="base64", length=4 * 1024 * 1024)

        assert result["error"] == "size_limit_exceeded"
        ctrl.switch_to_host.assert_not_called()

    def test_length_over_max_bytes_says_raise_max_bytes(self, env):
        # The caller is already reading a range: the fix is max_bytes.
        ctrl, _, _ = env

        result = self._cat(
            path="/f", offset=0, length=2 * 1024 * 1024, max_bytes=1024 * 1024
        )

        assert result["error"] == "size_limit_exceeded"
        assert "max_bytes=2097152" in result["suggestion"]
        ctrl.switch_to_host.assert_not_called()

    def test_length_over_server_limit_says_read_less(self, env):
        ctrl, _, _ = env

        result = self._cat(path="/f", encoding="hex", length=3 * 1024 * 1024)

        assert result["error"] == "size_limit_exceeded"
        assert "at most 2097152 bytes per call" in result["suggestion"]
        assert result["max_read_bytes"] == 2 * 1024 * 1024

    def test_offset_past_end(self, env):
        from labctl.sdwire.controller import SDWireArgumentError

        ctrl, _, _ = env
        ctrl.read_file.side_effect = SDWireArgumentError(
            "offset_out_of_range", "offset 9 is past the end of the file (3 bytes)"
        )

        result = self._cat(path="/f", offset=9)

        assert result["error"] == "offset_out_of_range"
        ctrl.switch_to_dut.assert_called_once()

    def test_hash(self, env):
        ctrl, claim_check, _ = env
        ctrl.hash_file.return_value = {
            "algorithm": "md5",
            "digest": "d41d8cd98f00b204e9800998ecf8427e",
            "size": 8388608,
            "offset": 0,
            "bytes_hashed": 8388608,
        }

        result = self._hash(path="/slmstore/files.lfs", algorithm="md5")

        ctrl.hash_file.assert_called_once_with(
            partition=1,
            path="/slmstore/files.lfs",
            algorithm="md5",
            offset=0,
            length=None,
        )
        assert result["digest"] == "d41d8cd98f00b204e9800998ecf8427e"
        assert result["sbc_name"] == "test-sbc-1"
        assert result["path"] == "/slmstore/files.lfs"
        claim_check.assert_called_once_with(ANY, "test-sbc-1", mutating=True)
        ctrl.switch_to_host.assert_called_once()
        ctrl.switch_to_dut.assert_called_once()

    def test_hash_keeps_claim_alive_from_switch_to_restore(self, env):
        # The wait for the card can take long too (#79 review 3).
        ctrl, _, _ = env
        started = self.keepalive.return_value.start
        stop = started.return_value.stop
        seen = []

        def note(step):
            def record(*args, **kwargs):
                seen.append((step, started.called, stop.called))
                return {"digest": "00"}

            return record

        ctrl.switch_to_host.side_effect = note("host")
        ctrl.wait_for_host.side_effect = note("wait")
        ctrl.hash_file.side_effect = note("hash")
        ctrl.switch_to_dut.side_effect = note("dut")

        self._hash(path="/f")

        self.keepalive.assert_called_once_with(ANY, "test-sbc-1")
        assert seen == [
            ("host", True, False),
            ("wait", True, False),
            ("hash", True, False),
            ("dut", True, False),
        ]
        stop.assert_called_once()

    def test_cat_keeps_claim_alive_from_switch_to_restore(self, env):
        ctrl, _, _ = env
        started = self.keepalive.return_value.start
        stop = started.return_value.stop
        seen = []

        def note(step):
            def record(*args, **kwargs):
                seen.append((step, started.called, stop.called))
                return {"content": "x", "encoding": "text"}

            return record

        ctrl.switch_to_host.side_effect = note("host")
        ctrl.wait_for_host.side_effect = note("wait")
        ctrl.read_file.side_effect = note("read")
        ctrl.switch_to_dut.side_effect = note("dut")

        self._cat(path="/f")

        self.keepalive.assert_called_once_with(ANY, "test-sbc-1")
        assert [s[1:] for s in seen] == [(True, False)] * 4
        stop.assert_called_once()

    def test_hash_stops_keepalive_on_error(self, env):
        ctrl, _, _ = env
        ctrl.hash_file.side_effect = FileNotFoundError("/f")

        result = self._hash(path="/f")

        assert result["error"] == "path_not_found"
        self.keepalive.return_value.start.return_value.stop.assert_called_once()

    @pytest.mark.parametrize("tool", ["cat", "hash"])
    def test_keepalive_stopped_when_restore_raises_non_runtime_error(self, env, tool):
        # A USBError (an OSError) from the switch back must not leave the
        # keepalive renewing the claim (#79 review 6), and is reported as
        # a failed restore: the card is still on the host (#79 review 8).
        ctrl, _, _ = env
        ctrl.read_file.return_value = {"content": "x", "encoding": "text"}
        ctrl.hash_file.return_value = {"digest": "00"}
        ctrl.switch_to_dut.side_effect = OSError(19, "No such device")

        result = getattr(self, f"_{tool}")(path="/f")

        assert result["error"] == "cleanup_failed"
        assert "No such device" in result["message"]
        assert "prior_response" in result
        self.keepalive.return_value.start.return_value.stop.assert_called_once()

    def test_length_over_limit_without_max_bytes_names_the_limit(self, env):
        # max_bytes was never sent: the refusal doesn't quote it (#79
        # review 8).
        ctrl, _, _ = env

        result = self._cat(path="/f", encoding="base64", length=5 * 1024 * 1024)

        assert result["error"] == "size_limit_exceeded"
        assert result["message"].startswith(
            "length 5242880 is over this server's per-call limit (3145728"
        )
        assert "max_bytes" not in result["message"]
        ctrl.switch_to_host.assert_not_called()

    @pytest.mark.parametrize(
        "kwargs, expected",
        [
            ({}, "File is not valid UTF-8: /f"),
            ({"offset": 1000, "length": 4096}, "starts or ends inside a UTF-8"),
            ({"offset": 7}, "starts or ends inside a UTF-8"),
        ],
    )
    def test_binary_content_names_a_cut_range(self, env, kwargs, expected):
        ctrl, _, _ = env
        ctrl.read_file.side_effect = ValueError("binary_content")

        result = self._cat(path="/f", **kwargs)

        assert result["error"] == "binary_content"
        assert expected in result["message"]
        assert "base64" in result["suggestion"]

    def test_lowered_max_bytes_named_in_refusal(self, env):
        # The refusal names the caller's max_bytes, not only the lowered one.
        from labctl.sdwire.controller import SDWireArgumentError

        ctrl, _, _ = env
        ctrl.read_file.side_effect = SDWireArgumentError(
            "size_limit_exceeded", "File exceeds max_bytes (5242880 > 3145728)"
        )

        result = self._cat(path="/f", max_bytes=10485760)

        assert result["error"] == "size_limit_exceeded"
        assert "max_bytes 10485760 was lowered" in result["message"]
        assert "3145728" in result["message"]

    def test_max_bytes_within_limit_not_called_lowered(self, env):
        from labctl.sdwire.controller import SDWireArgumentError

        ctrl, _, _ = env
        ctrl.read_file.side_effect = SDWireArgumentError(
            "size_limit_exceeded", "File exceeds max_bytes (5242880 > 1024)"
        )

        result = self._cat(path="/f", max_bytes=1024)

        assert "lowered" not in result["message"]

    def test_hash_algorithm_unavailable_refused_before_switching(self, env):
        ctrl, _, _ = env

        with patch("hashlib.new", side_effect=ValueError("unsupported hash type")):
            result = self._hash(path="/f", algorithm="md5")

        assert result["error"] == "algorithm_unavailable"
        ctrl.switch_to_host.assert_not_called()

    @pytest.mark.parametrize(
        "kwargs", [{"algorithm": "sha3"}, {"offset": -1}, {"length": -1}]
    )
    def test_hash_bad_arguments_refused_before_switching(self, env, kwargs):
        ctrl, _, _ = env

        result = self._hash(path="/f", **kwargs)

        assert result["error"] == "invalid_argument"
        ctrl.switch_to_host.assert_not_called()

    @pytest.mark.parametrize(
        "exc, error",
        [
            (FileNotFoundError("/f"), "path_not_found"),
            (IsADirectoryError("/f"), "not_a_file"),
            (PermissionError("/f"), "permission_denied"),
            (RuntimeError("Failed to mount /dev/sdx1"), "fs_unsupported"),
        ],
    )
    def test_hash_errors_restore_card(self, env, exc, error):
        ctrl, _, _ = env
        ctrl.hash_file.side_effect = exc

        result = self._hash(path="/f")

        assert result["error"] == error
        ctrl.switch_to_dut.assert_called_once()

    def test_hash_refuses_powered_on_board(self, env, board_off):
        from labctl.power.base import PowerState

        ctrl, _, _ = env
        board_off.get_state.return_value = PowerState.ON

        result = self._hash(path="/f")

        assert result["error"] == "powered_on"
        ctrl.switch_to_host.assert_not_called()
        ctrl.hash_file.assert_not_called()

    def test_hash_reads_card_on_host_in_place(self, env):
        ctrl, _, _ = env
        ctrl.card_on_host.return_value = True
        ctrl.hash_file.return_value = {"algorithm": "sha256", "digest": "00"}

        result = self._hash(path="/f")

        assert result["digest"] == "00"
        ctrl.switch_to_host.assert_not_called()
        ctrl.switch_to_dut.assert_not_called()


# ---------------------------------------------------------------------------
# Device custody (#84, #85): custody_id on claim_sbc, the release statement
# on release_sbc, get_custody.
# ---------------------------------------------------------------------------


def _other_holder(manager, *, session="other-session", statement=None, agent="other"):
    """Another agent claims test-sbc-1 and releases it with ``statement``."""
    manager.claim_sbc(
        sbc_name="test-sbc-1",
        agent_name=agent,
        session_id=session,
        session_kind="mcp-stdio",
        duration_seconds=600,
        reason="their work",
    )
    return manager.release_claim("test-sbc-1", session, statement=statement)


def _digest(transport_session: str) -> str:
    """The HTTP custody ID's stand-in for a transport session."""
    import hashlib

    return hashlib.sha256(transport_session.encode()).hexdigest()[:16]


class _FakeContext:
    """What _transport_session_id reads from an injected Context."""

    def __init__(self, headers=None, error=None):
        self._headers = headers
        self._error = error

    @property
    def headers(self):
        if self._error is not None:
            raise self._error
        return self._headers


class TestMcpCustodyIdentity:
    """The default custody identity: the session over stdio, the session
    plus the transport session over HTTP (#84 §1)."""

    def test_stdio_default_is_session_id(self, claims_env):
        from labctl import mcp_server

        assert mcp_server._default_custody_id() == "test-session-1"
        assert mcp_server._default_custody_id(None) == "test-session-1"

    def test_http_default_appends_transport_session(self, claims_env):
        from starlette.datastructures import Headers

        from labctl import mcp_server

        # Starlette's headers, as the SDK passes them: case-insensitive.
        ctx = _FakeContext(Headers({"Mcp-Session-Id": "abc123"}))
        with patch("labctl.mcp_server._authenticated_user", return_value="alice"):
            assert mcp_server._default_custody_id(ctx) == (
                "test-session-1:alice#" + _digest("abc123")
            )

    @pytest.mark.parametrize(
        "ctx",
        [
            _FakeContext(None),  # stdio: no headers
            _FakeContext({}),  # a request without the header
            _FakeContext({"mcp-session-id": "  "}),
            _FakeContext(error=ValueError("outside a request")),
        ],
    )
    def test_without_transport_session_falls_back(self, claims_env, ctx):
        from labctl import mcp_server

        assert mcp_server._default_custody_id(ctx) == "test-session-1"

    def test_ctx_hidden_from_input_schemas(self):
        """The SDK injects the Context; clients never see it."""
        import anyio

        from labctl.mcp_server import mcp

        schemas = {t.name: t.input_schema for t in anyio.run(mcp.list_tools)}
        assert set(schemas["get_custody"]["properties"]) == {
            "sbc_name",
            "custody_id",
            "since",
        }
        assert "custody_id" in schemas["claim_sbc"]["properties"]
        assert "ctx" not in schemas["claim_sbc"]["properties"]
        assert set(schemas["release_sbc"]["properties"]) == {
            "sbc_name",
            "summary",
            "functional_state",
            "functional",
            "fingerprint",
        }

    def test_sdk_call_without_request_uses_session_id(self, claims_env):
        """Through the SDK's own call_tool (no HTTP request), the injected
        Context has no headers: the stdio default."""
        import anyio

        from labctl.mcp_server import mcp

        result = anyio.run(
            mcp.call_tool, "claim_sbc", {"sbc_name": "test-sbc-1", "reason": "r"}
        )
        assert not result.is_error, result
        body = json.loads(result.content[0].text)
        assert body["status"] == "claimed"
        assert body["claim"]["custody_id"] == "test-session-1"
        assert claims_env.get_active_claim("test-sbc-1").custody_id == (
            "test-session-1"
        )


class TestMcpClaimCustody:
    def test_first_claim_has_no_earlier_claim(self, claims_env):
        from labctl.mcp_server import claim_sbc

        result = json.loads(claim_sbc(sbc_name="test-sbc-1", reason="r"))
        assert result["status"] == "claimed"
        custody = result["custody"]
        assert custody["activity_since_your_release"] is True
        assert custody["baseline"] is None
        assert custody["history_complete"] is False
        assert result["claim"]["custody_id"] == "test-session-1"

    def test_reclaim_after_own_release_is_unchanged(self, claims_env):
        from labctl.mcp_server import claim_sbc, release_sbc

        claim_sbc(sbc_name="test-sbc-1", reason="r")
        release_sbc(sbc_name="test-sbc-1")
        result = json.loads(claim_sbc(sbc_name="test-sbc-1", reason="again"))
        custody = result["custody"]
        assert set(custody) == {
            "activity_since_your_release",
            "baseline",
            "history_complete",
        }
        assert custody["activity_since_your_release"] is False
        assert custody["history_complete"] is True
        released = claims_env.list_claim_history("test-sbc-1")[0]
        from labctl.core import timeutil

        assert custody["baseline"] == timeutil.iso(released.released_at)

    def test_explicit_custody_id_spans_sessions(self, claims_env):
        """The same custody_id from a new session continues the record."""
        from labctl.mcp_server import claim_sbc, release_sbc

        result = json.loads(
            claim_sbc(sbc_name="test-sbc-1", reason="r", custody_id="  agent-x  ")
        )
        assert result["claim"]["custody_id"] == "agent-x"
        release_sbc(sbc_name="test-sbc-1")
        with patch("labctl.mcp_server._SESSION_ID", "test-session-2"):
            again = json.loads(
                claim_sbc(sbc_name="test-sbc-1", reason="r", custody_id="agent-x")
            )
            fresh = json.loads(claim_sbc(sbc_name="test-sbc-2", reason="r"))
        assert again["custody"]["activity_since_your_release"] is False
        assert fresh["claim"]["custody_id"] == "test-session-2"

    def test_blank_custody_id_means_default(self, claims_env):
        from labctl.mcp_server import claim_sbc

        result = json.loads(
            claim_sbc(sbc_name="test-sbc-1", reason="r", custody_id=" ")
        )
        assert result["claim"]["custody_id"] == "test-session-1"

    @pytest.mark.parametrize("bad", ["x" * 129, "a\x00b", "a​b", 5, ["a"]])
    def test_invalid_custody_id_claims_nothing(self, claims_env, bad):
        from labctl import mcp_server

        with patch("labctl.mcp_server._set_agent_name") as remember:
            result = json.loads(
                mcp_server.claim_sbc(
                    sbc_name="test-sbc-1",
                    reason="r",
                    agent_name="someone",
                    custody_id=bad,
                )
            )
        assert result["error"] == "invalid_custody_id"
        assert result["message"]
        assert claims_env.get_open_claim("test-sbc-1") is None
        remember.assert_not_called()

    def test_already_claimed_has_custody_and_keeps_custody_id(self, claims_env):
        from labctl.mcp_server import claim_sbc

        claim_sbc(sbc_name="test-sbc-1", reason="r", custody_id="first")
        result = json.loads(
            claim_sbc(sbc_name="test-sbc-1", reason="r", custody_id="second")
        )
        assert result["status"] == "already_claimed"
        assert result["claim"]["custody_id"] == "first"
        assert claims_env.get_active_claim("test-sbc-1").custody_id == "first"
        # Your own claim: reported for its custody_id, never as another
        # holder, whatever custody_id you pass (the note says it wasn't
        # applied).
        assert result["custody"] == claims_env.get_custody("test-sbc-1", "first")
        assert "'second' was not applied" in result["note"]
        assert "'first'" in result["note"]

    def test_own_claim_with_other_id_matches_bare_get_custody(self, claims_env):
        """claim_sbc's block on your own claim with another custody_id is
        what a bare get_custody then reports, and never lists your own
        claim as a holder."""
        from labctl import mcp_server
        from labctl.mcp_server import claim_sbc, get_custody, release_sbc

        claim_sbc(sbc_name="test-sbc-1", reason="r", custody_id="X")
        release_sbc(sbc_name="test-sbc-1")
        claim_sbc(sbc_name="test-sbc-1", reason="r", custody_id="Y")
        own = claims_env.get_active_claim("test-sbc-1").custody_id
        assert own == "Y"
        again = json.loads(claim_sbc(sbc_name="test-sbc-1", reason="r", custody_id="X"))
        assert again["status"] == "already_claimed"
        assert again["note"] == (
            "custody_id 'X' was not applied: your claim keeps its custody_id "
            "'Y'. Release it and claim again to change it."
        )
        bare = json.loads(get_custody(sbc_name="test-sbc-1"))
        assert bare == {
            "sbc_name": "test-sbc-1",
            **claims_env.get_custody("test-sbc-1", own, full=True),
        }
        assert again["custody"] == claims_env.get_custody("test-sbc-1", own)
        assert own not in [h["custody_id"] for h in bare["holders_since"]]
        assert mcp_server._given_custody_id(None, "test-sbc-1") == "Y"

    def test_bare_claim_uses_the_remembered_custody_id(self, claims_env):
        """Claim with X, release: a bare get_custody and then a bare
        claim_sbc report for X (same baseline), and the claim stores X."""
        from labctl.mcp_server import claim_sbc, get_custody, release_sbc

        claim_sbc(sbc_name="test-sbc-1", reason="r", custody_id="X")
        release_sbc(sbc_name="test-sbc-1")
        bare = json.loads(get_custody(sbc_name="test-sbc-1"))
        claimed = json.loads(claim_sbc(sbc_name="test-sbc-1", reason="r"))
        assert bare["baseline"] is not None
        assert claimed["custody"]["baseline"] == bare["baseline"]
        assert claimed["claim"]["custody_id"] == "X"
        assert claims_env.get_active_claim("test-sbc-1").custody_id == "X"
        assert claimed["custody"].get("holders_since", []) == []
        assert claimed["custody"]["activity_since_your_release"] is False

    def test_bare_claim_uses_the_remembered_custody_id_over_http(self, claims_env):
        """The same per connection: A's bare claim uses X; B's bare claim
        (same user, another connection) still uses its own default."""
        from starlette.datastructures import Headers

        from labctl.mcp_server import claim_sbc, get_custody, release_sbc

        a = _FakeContext(Headers({"Mcp-Session-Id": "conn-a"}))
        b = _FakeContext(Headers({"Mcp-Session-Id": "conn-b"}))
        with (
            patch("labctl.mcp_server._SESSION_KIND", "mcp-http"),
            patch("labctl.mcp_server._SESSION_ID", "mcp-http:1-1"),
            patch("labctl.mcp_server._authenticated_user", return_value="alice"),
        ):
            claim_sbc(sbc_name="test-sbc-1", reason="r", custody_id="X", ctx=a)
            release_sbc(sbc_name="test-sbc-1")
            bare = json.loads(get_custody(sbc_name="test-sbc-1", ctx=a))
            mine = json.loads(claim_sbc(sbc_name="test-sbc-1", reason="r", ctx=a))
            stored = claims_env.get_active_claim("test-sbc-1").custody_id
            release_sbc(sbc_name="test-sbc-1")
            theirs = json.loads(claim_sbc(sbc_name="test-sbc-1", reason="r", ctx=b))
        assert mine["custody"]["baseline"] == bare["baseline"] is not None
        assert stored == "X"
        assert mine["custody"].get("holders_since", []) == []
        assert theirs["claim"]["custody_id"] == (
            "mcp-http:1-1:alice#" + _digest("conn-b")
        )
        assert theirs["custody"]["baseline"] is None

    def test_other_sessions_claim_note_says_report_is_for_given_id(self, claims_env):
        """Another connection of the same user, with an explicit
        custody_id, on a claim held by the first: the note says the held
        claim keeps its custody_id and the report is for the given one."""
        from starlette.datastructures import Headers

        from labctl.mcp_server import claim_sbc

        a = _FakeContext(Headers({"Mcp-Session-Id": "conn-a"}))
        b = _FakeContext(Headers({"Mcp-Session-Id": "conn-b"}))
        with (
            patch("labctl.mcp_server._SESSION_KIND", "mcp-http"),
            patch("labctl.mcp_server._SESSION_ID", "mcp-http:1-1"),
            patch("labctl.mcp_server._authenticated_user", return_value="alice"),
        ):
            claim_sbc(sbc_name="test-sbc-1", reason="r", custody_id="Y", ctx=a)
            theirs = json.loads(
                claim_sbc(sbc_name="test-sbc-1", reason="r", custody_id="X", ctx=b)
            )
        assert theirs["status"] == "already_claimed"
        assert theirs["note"] == (
            "custody_id 'X' was not applied: the held claim (another session "
            "of yours) keeps custody_id 'Y'; this report is for 'X'."
        )
        assert theirs["custody"] == claims_env.get_custody("test-sbc-1", "X")

    def test_own_claim_with_other_id_over_http(self, claims_env):
        """Over HTTP the same, per connection: A's own claim with another
        id is reported for its custody_id; B (same user, another
        connection) with an explicit id is reported for that id."""
        from starlette.datastructures import Headers

        from labctl.mcp_server import claim_sbc, get_custody

        a = _FakeContext(Headers({"Mcp-Session-Id": "conn-a"}))
        b = _FakeContext(Headers({"Mcp-Session-Id": "conn-b"}))
        with (
            patch("labctl.mcp_server._SESSION_KIND", "mcp-http"),
            patch("labctl.mcp_server._SESSION_ID", "mcp-http:1-1"),
            patch("labctl.mcp_server._authenticated_user", return_value="alice"),
        ):
            claim_sbc(sbc_name="test-sbc-1", reason="r", ctx=a)
            a_id = claims_env.get_active_claim("test-sbc-1").custody_id
            mine = json.loads(
                claim_sbc(sbc_name="test-sbc-1", reason="r", custody_id="X", ctx=a)
            )
            bare = json.loads(get_custody(sbc_name="test-sbc-1", ctx=a))
            theirs = json.loads(
                claim_sbc(sbc_name="test-sbc-1", reason="r", custody_id="Y", ctx=b)
            )
        assert a_id.endswith("#" + _digest("conn-a"))
        assert "'X' was not applied" in mine["note"]
        assert mine["custody"] == claims_env.get_custody("test-sbc-1", a_id)
        assert bare == {
            "sbc_name": "test-sbc-1",
            **claims_env.get_custody("test-sbc-1", a_id, full=True),
        }
        assert a_id not in [h["custody_id"] for h in bare["holders_since"]]
        assert "'Y' was not applied" in theirs["note"]
        assert theirs["custody"] == claims_env.get_custody("test-sbc-1", "Y")

    def test_two_connections_round_trip(self, claims_env):
        """Connection A claims as task-a and releases it broken; B's bare
        claim sees task-a with the warning; A's bare claim reuses task-a
        and sees B; bare get_custody on each reports for its own."""
        from starlette.datastructures import Headers

        from labctl.mcp_server import claim_sbc, get_custody, release_sbc

        a = _FakeContext(Headers({"Mcp-Session-Id": "conn-a"}))
        b = _FakeContext(Headers({"Mcp-Session-Id": "conn-b"}))
        board = "test-sbc-1"
        with (
            patch("labctl.mcp_server._SESSION_KIND", "mcp-http"),
            patch("labctl.mcp_server._SESSION_ID", "mcp-http:5-5"),
            patch("labctl.mcp_server._authenticated_user", return_value="alice"),
        ):
            first = json.loads(claim_sbc(board, reason="a", custody_id="task-a", ctx=a))
            assert first["claim"]["custody_id"] == "task-a"
            release_sbc(board, functional="no", functional_state="no boot")
            by_b = json.loads(claim_sbc(board, reason="b", ctx=b))
            assert [h["custody_id"] for h in by_b["custody"]["holders_since"]] == [
                "task-a"
            ]
            assert "not functional" in by_b["custody"]["warning"]
            assert by_b["claim"]["custody_id"] == (
                "mcp-http:5-5:alice#" + _digest("conn-b")
            )
            release_sbc(board, summary="b was here")
            by_a = json.loads(claim_sbc(board, reason="a again", ctx=a))
            assert by_a["claim"]["custody_id"] == "task-a"
            holders = by_a["custody"]["holders_since"]
            assert [h["statement"]["summary"] for h in holders] == ["b was here"]
            on_a = json.loads(get_custody(board, ctx=a))
            on_b = json.loads(get_custody(board, ctx=b))
        # A holds it as task-a: B, since task-a's release, is the holder.
        assert [h["statement"]["summary"] for h in on_a["holders_since"]] == [
            "b was here"
        ]
        assert on_b["history_complete"] is True
        assert [(h["custody_id"], h["ended"]) for h in on_b["holders_since"]] == [
            ("task-a", "active")
        ]

    def test_unapplied_custody_id_is_not_remembered(self, claims_env):
        """Re-claiming your claim with another custody_id doesn't make it
        yours: later bare calls use the claim's."""
        from labctl.mcp_server import claim_sbc, get_custody, release_sbc

        claim_sbc("test-sbc-1", reason="r", custody_id="A")
        again = json.loads(claim_sbc("test-sbc-1", reason="r", custody_id="B"))
        assert "not applied" in again["note"]
        release_sbc("test-sbc-1")
        bare = json.loads(get_custody("test-sbc-1"))
        assert bare["activity_since_your_release"] is False
        assert claims_env.get_custody("test-sbc-1", "A")["baseline"] == (
            bare["baseline"]
        )
        assert (
            json.loads(claim_sbc("test-sbc-1", reason="r"))["claim"]["custody_id"]
            == "A"
        )

    def test_custody_failure_after_claim_is_reported_not_raised(self, claims_env):
        """The claim is made: a failing custody lookup is reported in
        ``custody``, not as a tool error."""
        from labctl.mcp_server import claim_sbc

        with patch.object(
            type(claims_env),
            "get_custody",
            side_effect=RuntimeError("database is locked"),
        ):
            result = json.loads(claim_sbc(sbc_name="test-sbc-1", reason="r"))
            again = json.loads(claim_sbc(sbc_name="test-sbc-1", reason="r"))
        assert result["status"] == "claimed"
        assert result["custody"] == {
            "error": "custody_unavailable",
            "message": "database is locked",
        }
        assert again["status"] == "already_claimed"
        assert again["custody"]["error"] == "custody_unavailable"
        assert claims_env.get_active_claim("test-sbc-1") is not None

    @pytest.mark.parametrize("since", ["", "   "])
    def test_get_custody_blank_since_is_none(self, claims_env, since):
        from labctl.mcp_server import get_custody

        assert json.loads(get_custody("test-sbc-1", since=since)) == json.loads(
            get_custody("test-sbc-1")
        )

    @pytest.mark.parametrize("custody_id", [None, "first"])
    def test_already_claimed_without_different_id_has_no_note(
        self, claims_env, custody_id
    ):
        from labctl.mcp_server import claim_sbc

        claim_sbc(sbc_name="test-sbc-1", reason="r", custody_id="first")
        result = json.loads(
            claim_sbc(sbc_name="test-sbc-1", reason="r", custody_id=custody_id)
        )
        assert result["status"] == "already_claimed"
        assert result["custody"]["baseline"] is None
        assert "note" not in result

    def test_already_claimed_notes_combine(self, claims_env):
        """The session-hold note and the custody note both reach the
        caller."""
        from labctl.mcp_server import claim_sbc

        claim_sbc(sbc_name="test-sbc-1", reason="r", custody_id="first")
        result = json.loads(
            claim_sbc(
                sbc_name="test-sbc-1",
                hold="session",
                duration_minutes=10,
                custody_id="second",
            )
        )
        assert result["status"] == "already_claimed"
        assert "duration_minutes is not used" in result["note"]
        assert "'second' was not applied" in result["note"]

    def test_claim_shows_previous_holder_and_statement(self, claims_env):
        from labctl.core.models import ReleaseStatement
        from labctl.mcp_server import claim_sbc

        _other_holder(
            claims_env,
            statement=ReleaseStatement(
                summary="flashed a test kernel",
                functional="no",
                functional_state="hangs in U-Boot",
                fingerprint={"kernel": "6.6.1-test"},
            ),
        )
        result = json.loads(claim_sbc(sbc_name="test-sbc-1", reason="r"))
        custody = result["custody"]
        assert custody["activity_since_your_release"] is True
        [holder] = custody["holders_since"]
        assert holder["agent_name"] == "other"
        assert holder["statement"]["functional"] == "no"
        assert holder["statement"]["summary"] == "flashed a test kernel"
        assert custody["last_fingerprint"] == {"kernel": "6.6.1-test"}
        assert "not functional: hangs in U-Boot" in custody["warning"]

    def test_custody_works_with_claims_disabled(self, claims_env):
        from labctl import mcp_server

        mcp_server._get_config().claims.enabled = False
        result = json.loads(mcp_server.claim_sbc(sbc_name="test-sbc-1", reason="r"))
        assert result["status"] == "claimed"
        assert result["custody"]["activity_since_your_release"] is True

    def test_claim_result_has_no_notice_block(self, claims_env):
        """claim_sbc's result is unchanged in shape: custody is a key of
        the first block; no claim notices block is added for it."""
        import anyio

        from labctl.mcp_server import mcp

        result = anyio.run(
            mcp.call_tool, "claim_sbc", {"sbc_name": "test-sbc-1", "reason": "r"}
        )
        assert len(result.content) == 1
        assert "custody" in json.loads(result.content[0].text)


class TestMcpReleaseStatement:
    def test_plain_release_unchanged_plus_statement(self, claims_env):
        from labctl.mcp_server import claim_sbc, release_sbc

        claim_sbc(sbc_name="test-sbc-1", reason="r")
        result = json.loads(release_sbc(sbc_name="test-sbc-1"))
        assert result["status"] == "released"
        assert result["sbc_name"] == "test-sbc-1"
        assert result["statement"] == {
            "summary": None,
            "functional_state": None,
            "functional": "unknown",
            "fingerprint": None,
        }
        assert "observed" in result

    def test_statement_stored_and_shown_to_next_claimant(self, claims_env):
        from labctl.mcp_server import claim_sbc, get_custody, release_sbc

        claim_sbc(sbc_name="test-sbc-1", reason="r", agent_name="first-agent")
        result = json.loads(
            release_sbc(
                sbc_name="test-sbc-1",
                summary="  updated the bootloader  ",
                functional_state="boots to login",
                functional="YES",
                fingerprint={"uname -r": "6.6.1", "u-boot": "2024.04"},
            )
        )
        assert result["statement"] == {
            "summary": "updated the bootloader",
            "functional_state": "boots to login",
            "functional": "yes",
            "fingerprint": {"uname -r": "6.6.1", "u-boot": "2024.04"},
        }
        released = claims_env.list_claim_history("test-sbc-1")[0]
        assert released.statement_dict() == result["statement"]
        assert result["observed"] == released.release_observed

        with patch("labctl.mcp_server._SESSION_ID", "test-session-2"):
            claimed = json.loads(
                claim_sbc(sbc_name="test-sbc-1", reason="r", agent_name="second")
            )
            full = json.loads(get_custody(sbc_name="test-sbc-1"))
        [holder] = claimed["custody"]["holders_since"]
        assert holder["custody_id"] == "test-session-1"
        assert holder["statement"]["summary"] == "updated the bootloader"
        assert claimed["custody"]["last_fingerprint"] == {
            "uname -r": "6.6.1",
            "u-boot": "2024.04",
        }
        assert full["holders_since"][0]["observed"] == released.release_observed

    @pytest.mark.parametrize(
        "kwargs,field",
        [
            ({"summary": "x" * 2049}, "summary"),
            ({"functional_state": "é" * 513}, "functional_state"),
            ({"functional": "maybe"}, "functional"),
            ({"fingerprint": {"a": 1}}, "fingerprint"),
            ({"fingerprint": {f"k{i}": "v" for i in range(33)}}, "fingerprint"),
            ({"fingerprint": ["a"]}, "fingerprint"),
            ({"summary": 5}, "summary"),
        ],
    )
    def test_invalid_statement_releases_nothing(self, claims_env, kwargs, field):
        from labctl.mcp_server import claim_sbc, release_sbc

        claim_sbc(sbc_name="test-sbc-1", reason="r")
        result = json.loads(release_sbc(sbc_name="test-sbc-1", **kwargs))
        assert result["error"] == "invalid_release_statement"
        assert result["field"] == field
        assert "Nothing was released" in result["message"]
        assert claims_env.get_active_claim("test-sbc-1") is not None

    def test_statement_checked_before_claim(self, claims_env):
        """A bad statement is reported even without a claim: nothing to
        release either way, and the caller fixes the statement first."""
        from labctl.mcp_server import release_sbc

        result = json.loads(release_sbc(sbc_name="test-sbc-1", functional="maybe"))
        assert result["error"] == "invalid_release_statement"

    def test_release_errors_unchanged(self, claims_env):
        from labctl.mcp_server import release_sbc

        assert (
            json.loads(release_sbc(sbc_name="test-sbc-1", summary="s"))["error"]
            == "claim_not_found"
        )
        assert json.loads(release_sbc(sbc_name="ghost"))["error"] == "unknown_sbc"

    def test_release_through_sdk(self, claims_env):
        import anyio

        from labctl.mcp_server import claim_sbc, mcp

        claim_sbc(sbc_name="test-sbc-1", reason="r")
        result = anyio.run(
            mcp.call_tool,
            "release_sbc",
            {
                "sbc_name": "test-sbc-1",
                "functional": "no",
                "fingerprint": {"k": "v"},
            },
        )
        body = json.loads(result.content[0].text)
        assert body["statement"]["functional"] == "no"
        assert body["statement"]["fingerprint"] == {"k": "v"}


class TestMcpGetCustody:
    FULL_KEYS = {
        "sbc_name",
        "activity_since_your_release",
        "baseline",
        "history_complete",
        "holders_since",
        "actions_since",
        "actions_by_period",
        "last_fingerprint",
    }

    def test_default_is_callers_custody(self, claims_env):
        from labctl.mcp_server import claim_sbc, get_custody, release_sbc

        claim_sbc(sbc_name="test-sbc-1", reason="r")
        release_sbc(sbc_name="test-sbc-1")
        result = json.loads(get_custody(sbc_name="test-sbc-1"))
        assert set(result) == self.FULL_KEYS
        assert result["sbc_name"] == "test-sbc-1"
        assert result["activity_since_your_release"] is False
        assert result["holders_since"] == []
        assert result["actions_since"] == []
        assert result["last_fingerprint"] is None
        assert result == {
            "sbc_name": "test-sbc-1",
            **claims_env.get_custody("test-sbc-1", "test-session-1", full=True),
        }

    def test_blank_custody_id_means_default(self, claims_env):
        from labctl.mcp_server import get_custody

        assert json.loads(get_custody("test-sbc-1", custody_id="")) == json.loads(
            get_custody("test-sbc-1")
        )

    def test_explicit_custody_id(self, claims_env):
        from labctl.mcp_server import claim_sbc, get_custody, release_sbc

        claim_sbc(sbc_name="test-sbc-1", reason="r")
        release_sbc(sbc_name="test-sbc-1")
        _other_holder(claims_env)
        mine = json.loads(get_custody("test-sbc-1"))
        theirs = json.loads(get_custody("test-sbc-1", custody_id="other-session"))
        assert [h["agent_name"] for h in mine["holders_since"]] == ["other"]
        assert theirs["holders_since"] == []
        assert theirs["activity_since_your_release"] is False

    def test_since_replaces_baseline(self, claims_env):
        from labctl.mcp_server import claim_sbc, get_custody, release_sbc

        claim_sbc(sbc_name="test-sbc-1", reason="r")
        release_sbc(sbc_name="test-sbc-1")
        old = json.loads(get_custody("test-sbc-1", since="2020-01-01T00:00:00Z"))
        assert old["baseline"] == "2020-01-01T00:00:00.000000Z"
        assert old["history_complete"] is False
        assert old["activity_since_your_release"] is True
        future = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
        assert (
            json.loads(get_custody("test-sbc-1", since=future))[
                "activity_since_your_release"
            ]
            is False
        )

    def test_errors(self, claims_env):
        from labctl.mcp_server import get_custody

        assert json.loads(get_custody("ghost"))["error"] == "unknown_sbc"
        bad_since = json.loads(get_custody("test-sbc-1", since="yesterday"))
        assert bad_since["error"] == "invalid_since"
        assert "yesterday" in bad_since["message"]
        bad_id = json.loads(get_custody("test-sbc-1", custody_id=5))
        assert bad_id["error"] == "invalid_custody_id"

    def test_default_follows_claims_custody_id(self, claims_env):
        """After claim_sbc(custody_id=...), a bare get_custody reports for
        that identity: its own claim is no other holder."""
        from labctl.mcp_server import claim_sbc, get_custody, release_sbc

        claim_sbc(sbc_name="test-sbc-1", reason="r", custody_id="task-42")
        release_sbc(sbc_name="test-sbc-1", functional="yes")
        claim_sbc(sbc_name="test-sbc-1", reason="r", custody_id="task-42")
        result = json.loads(get_custody(sbc_name="test-sbc-1"))
        assert [h["custody_id"] for h in result["holders_since"]] == []
        assert result["activity_since_your_release"] is False
        assert result == {
            "sbc_name": "test-sbc-1",
            **claims_env.get_custody("test-sbc-1", "task-42", full=True),
        }

    def test_bare_claim_keeps_the_remembered_id(self, claims_env):
        """A bare claim_sbc uses (and keeps) the custody_id last used on
        the board; passing the default explicitly goes back to it."""
        from labctl.mcp_server import claim_sbc, get_custody, release_sbc

        claim_sbc(sbc_name="test-sbc-1", reason="r", custody_id="task-42")
        release_sbc(sbc_name="test-sbc-1")
        claim_sbc(sbc_name="test-sbc-1", reason="r")  # gives none
        assert claims_env.get_active_claim("test-sbc-1").custody_id == "task-42"
        release_sbc(sbc_name="test-sbc-1")
        result = json.loads(get_custody(sbc_name="test-sbc-1"))
        assert result == {
            "sbc_name": "test-sbc-1",
            **claims_env.get_custody("test-sbc-1", "task-42", full=True),
        }
        claim_sbc(sbc_name="test-sbc-1", reason="r", custody_id="test-session-1")
        release_sbc(sbc_name="test-sbc-1")
        claim_sbc(sbc_name="test-sbc-1", reason="r")
        assert claims_env.get_active_claim("test-sbc-1").custody_id == "test-session-1"

    def test_own_active_claim_on_a_board_after_claiming_another(self, claims_env):
        """Claim a with task-1, then b bare: a bare get_custody(a) is for
        task-1, so the caller's own claim on a is no other holder."""
        from labctl.mcp_server import claim_sbc, get_custody

        first = json.loads(
            claim_sbc(sbc_name="test-sbc-1", reason="r", custody_id="task-1")
        )
        assert first["status"] == "claimed"
        assert json.loads(claim_sbc(sbc_name="test-sbc-2", reason="r"))["status"] == (
            "claimed"
        )
        block = json.loads(get_custody(sbc_name="test-sbc-1"))
        assert [h for h in block["holders_since"] if h["custody_id"] == "task-1"] == []
        assert block == {
            "sbc_name": "test-sbc-1",
            **claims_env.get_custody("test-sbc-1", "task-1", full=True),
        }
        other = json.loads(get_custody(sbc_name="test-sbc-2"))
        assert other == {
            "sbc_name": "test-sbc-2",
            **claims_env.get_custody("test-sbc-2", "test-session-1", full=True),
        }

    def test_two_tasks_two_boards(self, claims_env):
        """task-A on a, then task-B on b: a bare get_custody(a) stays with
        task-A, including after a is released."""
        from labctl.mcp_server import claim_sbc, get_custody, release_sbc

        claim_sbc(sbc_name="test-sbc-1", reason="r", custody_id="task-A")
        release_sbc(sbc_name="test-sbc-1")
        claim_sbc(sbc_name="test-sbc-1", reason="r", custody_id="task-A")
        claim_sbc(sbc_name="test-sbc-2", reason="r", custody_id="task-B")
        block = json.loads(get_custody(sbc_name="test-sbc-1"))
        assert block["history_complete"] is True, block
        assert block["activity_since_your_release"] is False
        release_sbc(sbc_name="test-sbc-1")
        after = json.loads(get_custody(sbc_name="test-sbc-1"))
        assert after == {
            "sbc_name": "test-sbc-1",
            **claims_env.get_custody("test-sbc-1", "task-A", full=True),
        }
        assert json.loads(get_custody(sbc_name="test-sbc-2"))["holders_since"] == []

    def test_per_board_memory_over_http_two_connections(self, claims_env):
        """Over HTTP, per connection and per board: A's task on board 1
        and its bare claim on board 2 don't mix, and B's bare
        get_custody(board 1) is B's own default."""
        from starlette.datastructures import Headers

        from labctl.mcp_server import claim_sbc, get_custody

        a = _FakeContext(Headers({"Mcp-Session-Id": "conn-a"}))
        b = _FakeContext(Headers({"Mcp-Session-Id": "conn-b"}))
        with (
            patch("labctl.mcp_server._SESSION_KIND", "mcp-http"),
            patch("labctl.mcp_server._SESSION_ID", "mcp-http:1-1"),
            patch("labctl.mcp_server._authenticated_user", return_value="alice"),
        ):
            claim_sbc(sbc_name="test-sbc-1", reason="r", custody_id="task-1", ctx=a)
            claim_sbc(sbc_name="test-sbc-2", reason="r", ctx=a)
            mine = json.loads(get_custody(sbc_name="test-sbc-1", ctx=a))
            theirs = json.loads(get_custody(sbc_name="test-sbc-1", ctx=b))
            b2 = json.loads(get_custody(sbc_name="test-sbc-2", ctx=b))
        assert mine["holders_since"] == []
        assert [h["custody_id"] for h in theirs["holders_since"]] == ["task-1"]
        a_default = "mcp-http:1-1:alice#" + _digest("conn-a")
        assert [h["custody_id"] for h in b2["holders_since"]] == [a_default]

    def test_refused_claims_keep_the_remembered_id(self, claims_env):
        """Only a claim_sbc that claims (or finds the claim already yours)
        changes get_custody's default; every refusal leaves it."""
        from labctl import mcp_server
        from labctl.mcp_server import claim_sbc, release_sbc

        claim_sbc(sbc_name="test-sbc-1", reason="r", custody_id="task-42")
        release_sbc(sbc_name="test-sbc-1")
        claims_env.claim_sbc(
            sbc_name="test-sbc-2",
            agent_name="other",
            session_id="other-session",
            session_kind="cli",
            duration_seconds=600,
            reason="theirs",
        )
        refusals = [
            (dict(sbc_name="nope"), "unknown_sbc"),
            (dict(sbc_name="test-sbc-2"), "sbc_claimed"),
            (dict(sbc_name="test-sbc-2", custody_id="other"), "sbc_claimed"),
            (dict(sbc_name="test-sbc-1", hold="forever"), "invalid_hold"),
            (
                dict(sbc_name="test-sbc-1", duration_minutes=999),
                "duration_out_of_bounds",
            ),
            (dict(sbc_name="test-sbc-1", custody_id="x" * 129), "invalid_custody_id"),
        ]
        for kwargs, error in refusals:
            result = json.loads(claim_sbc(reason="r", **kwargs))
            assert result["error"] == error, (kwargs, result)
            assert mcp_server._custody_identity("test-sbc-1") == "task-42", kwargs
            assert mcp_server._given_custody_id(None, "test-sbc-2") is None

    def test_agent_name_required_keeps_the_remembered_id(self, claims_env):
        from labctl import mcp_server
        from labctl.mcp_server import claim_sbc

        claim_sbc(sbc_name="test-sbc-1", reason="r", custody_id="task-42")
        mcp_server._get_config().claims.require_agent_name = True
        with patch("labctl.mcp_server._AGENT_NAME", None):
            result = json.loads(claim_sbc(sbc_name="test-sbc-1", reason="r"))
        assert result["error"] == "agent_name_required"
        assert mcp_server._given_custody_id(None, "test-sbc-1") == "task-42"

    def test_bare_reclaim_of_own_claim_reports_for_its_custody_id(self, claims_env):
        """The caller's own held claim is never another holder to it."""
        from labctl import mcp_server
        from labctl.mcp_server import claim_sbc, get_custody, release_sbc

        claim_sbc(sbc_name="test-sbc-1", reason="r", custody_id="task-42")
        release_sbc(sbc_name="test-sbc-1", functional="yes")
        claim_sbc(sbc_name="test-sbc-1", reason="r", custody_id="task-42")
        mcp_server._GIVEN_CUSTODY_IDS.clear()  # e.g. forgotten meanwhile
        again = json.loads(claim_sbc(sbc_name="test-sbc-1", reason="r"))
        assert again["status"] == "already_claimed"
        assert again["custody"]["activity_since_your_release"] is False
        assert "holders_since" not in again["custody"] or not [
            h for h in again["custody"]["holders_since"] if h["custody_id"] == "task-42"
        ]
        assert "note" not in again
        bare = json.loads(get_custody(sbc_name="test-sbc-1"))
        assert bare["holders_since"] == []
        assert bare == {
            "sbc_name": "test-sbc-1",
            **claims_env.get_custody("test-sbc-1", "task-42", full=True),
        }

    def test_bare_reclaim_by_other_connection_keeps_its_default(self, claims_env):
        """Another connection of the same user (D015) still gets its own
        default identity, and sees the held claim as another holder."""
        from starlette.datastructures import Headers

        from labctl import mcp_server
        from labctl.mcp_server import claim_sbc

        a = _FakeContext(Headers({"Mcp-Session-Id": "conn-a"}))
        b = _FakeContext(Headers({"Mcp-Session-Id": "conn-b"}))
        with (
            patch("labctl.mcp_server._SESSION_KIND", "mcp-http"),
            patch("labctl.mcp_server._SESSION_ID", "mcp-http:1-1"),
            patch("labctl.mcp_server._authenticated_user", return_value="alice"),
        ):
            claim_sbc(sbc_name="test-sbc-1", reason="r", custody_id="task-42", ctx=a)
            mine = json.loads(claim_sbc(sbc_name="test-sbc-1", reason="r", ctx=a))
            other = json.loads(claim_sbc(sbc_name="test-sbc-1", reason="r", ctx=b))
            assert mcp_server._custody_identity("test-sbc-1", a) == "task-42"
            assert mcp_server._custody_identity(
                "test-sbc-1", b
            ) == "mcp-http:1-1:alice#" + _digest("conn-b")
        assert mine["status"] == other["status"] == "already_claimed"
        assert mine["custody"] == claims_env.get_custody("test-sbc-1", "task-42")
        assert mine["custody"].get("holders_since", []) == []
        assert other["custody"]["activity_since_your_release"] is True
        assert other["custody"]["holders_since"][0]["custody_id"] == "task-42"

    def test_bare_reclaim_of_own_default_claim_over_http(self, claims_env):
        from starlette.datastructures import Headers

        from labctl.mcp_server import claim_sbc

        a = _FakeContext(Headers({"Mcp-Session-Id": "conn-a"}))
        with (
            patch("labctl.mcp_server._SESSION_KIND", "mcp-http"),
            patch("labctl.mcp_server._SESSION_ID", "mcp-http:1-1"),
            patch("labctl.mcp_server._authenticated_user", return_value="alice"),
        ):
            claim_sbc(sbc_name="test-sbc-1", reason="r", ctx=a)
            again = json.loads(claim_sbc(sbc_name="test-sbc-1", reason="r", ctx=a))
        assert again["status"] == "already_claimed"
        assert again["custody"].get("holders_since", []) == []

    def test_own_claim_of_a_user_with_an_escaped_character(self, claims_env):
        """A username with a character the store escapes (a no-break
        space): the claim's custody_id is stored escaped, and the caller
        still recognises its own claim (no note, not another holder)."""
        from starlette.datastructures import Headers

        from labctl import mcp_server
        from labctl.mcp_server import claim_sbc, get_custody

        a = _FakeContext(Headers({"Mcp-Session-Id": "conn-a"}))
        with (
            patch("labctl.mcp_server._SESSION_KIND", "mcp-http"),
            patch("labctl.mcp_server._SESSION_ID", "mcp-http:1-1"),
            patch("labctl.mcp_server._authenticated_user", return_value="b\u00a0ob"),
        ):
            claim_sbc(sbc_name="test-sbc-1", reason="r", ctx=a)
            claim = claims_env.get_open_claim("test-sbc-1")
            assert claim.custody_id == "mcp-http:1-1:b<U+00A0>ob#" + _digest("conn-a")
            assert mcp_server._is_callers_own_claim(claim, a)
            again = json.loads(claim_sbc(sbc_name="test-sbc-1", reason="r", ctx=a))
            bare = json.loads(get_custody(sbc_name="test-sbc-1", ctx=a))
        assert again["status"] == "already_claimed"
        assert "note" not in again
        assert again["custody"].get("holders_since", []) == []
        assert bare["holders_since"] == []

    def test_invalid_custody_id_is_not_remembered(self, claims_env):
        from labctl import mcp_server
        from labctl.mcp_server import claim_sbc

        claim_sbc(sbc_name="test-sbc-1", reason="r", custody_id="task-42")
        claim_sbc(sbc_name="test-sbc-1", reason="r", custody_id="x" * 129)
        assert mcp_server._given_custody_id(None, "test-sbc-1") == "task-42"

    def test_given_custody_id_is_per_http_connection(self, claims_env):
        """Over HTTP it is kept per transport session: another connection
        of the same user still gets its own default."""
        from starlette.datastructures import Headers

        from labctl import mcp_server
        from labctl.mcp_server import claim_sbc, get_custody

        a = _FakeContext(Headers({"Mcp-Session-Id": "conn-a"}))
        b = _FakeContext(Headers({"Mcp-Session-Id": "conn-b"}))
        with (
            patch("labctl.mcp_server._SESSION_KIND", "mcp-http"),
            patch("labctl.mcp_server._SESSION_ID", "mcp-http:1-1"),
            patch("labctl.mcp_server._authenticated_user", return_value="alice"),
        ):
            claim_sbc(sbc_name="test-sbc-1", reason="r", custody_id="task-42", ctx=a)
            mine = json.loads(get_custody(sbc_name="test-sbc-1", ctx=a))
            other = json.loads(get_custody(sbc_name="test-sbc-1", ctx=b))
            assert mcp_server._custody_identity(
                "test-sbc-1", b
            ) == "mcp-http:1-1:alice#" + _digest("conn-b")
        assert mine["holders_since"] == []
        assert [h["custody_id"] for h in other["holders_since"]] == ["task-42"]
        assert other["activity_since_your_release"] is True

    def test_not_remembered_for_unidentifiable_http_caller(self, claims_env):
        """Unauthenticated HTTP without a transport session: the callers
        can't be told apart, so nothing is kept (as with agent_name)."""
        from labctl import mcp_server
        from labctl.mcp_server import claim_sbc

        with (
            patch("labctl.mcp_server._SESSION_KIND", "mcp-http"),
            patch("labctl.mcp_server._SESSION_ID", "mcp-http:1-1"),
        ):
            claim_sbc(sbc_name="test-sbc-1", reason="r", custody_id="task-42")
            assert mcp_server._GIVEN_CUSTODY_IDS == {}
            assert mcp_server._given_custody_id(None, "test-sbc-1") is None

    def test_given_custody_ids_are_capped(self, claims_env):
        from starlette.datastructures import Headers

        from labctl import mcp_server

        with (
            patch("labctl.mcp_server._GIVEN_CUSTODY_IDS_MAX", 3),
            patch("labctl.mcp_server._SESSION_KIND", "mcp-http"),
            patch("labctl.mcp_server._SESSION_ID", "mcp-http:1-1"),
        ):
            for n in range(5):
                ctx = _FakeContext(Headers({"Mcp-Session-Id": f"c{n}"}))
                mcp_server._remember_custody_id(ctx, "test-sbc-1", f"id-{n}")
            assert list(mcp_server._GIVEN_CUSTODY_IDS.values()) == [
                "id-2",
                "id-3",
                "id-4",
            ]

    def test_given_custody_ids_evict_oldest_first(self, claims_env):
        """The oldest entry goes first; remembering again makes an entry
        the newest."""
        from starlette.datastructures import Headers

        from labctl import mcp_server

        def ctx(name):
            return _FakeContext(Headers({"Mcp-Session-Id": name}))

        with (
            patch("labctl.mcp_server._GIVEN_CUSTODY_IDS_MAX", 3),
            patch("labctl.mcp_server._SESSION_KIND", "mcp-http"),
            patch("labctl.mcp_server._SESSION_ID", "mcp-http:1-1"),
        ):
            for n in range(4):
                mcp_server._remember_custody_id(ctx(f"t{n}"), "test-sbc-1", f"id{n}")
            assert mcp_server._given_custody_id(ctx("t0"), "test-sbc-1") is None
            assert mcp_server._given_custody_id(ctx("t3"), "test-sbc-1") == "id3"
            assert len(mcp_server._GIVEN_CUSTODY_IDS) == 3
            mcp_server._remember_custody_id(ctx("t1"), "test-sbc-1", "id1b")
            mcp_server._remember_custody_id(ctx("t9"), "test-sbc-1", "id9")
            assert mcp_server._given_custody_id(ctx("t1"), "test-sbc-1") == "id1b"
            assert mcp_server._given_custody_id(ctx("t2"), "test-sbc-1") is None

    def test_long_custody_id_is_a_lookup_key(self, claims_env):
        """get_custody looks up any stored id, even one longer than a
        caller may set (a derived id has no length limit)."""
        from labctl.mcp_server import get_custody

        result = json.loads(get_custody("test-sbc-1", custody_id="x" * 300))
        assert result["activity_since_your_release"] is True

    def test_annotations(self):
        from labctl.mcp_server import TOOL_ANNOTATIONS

        ann = TOOL_ANNOTATIONS["get_custody"]
        assert ann.title == "Get custody"
        assert ann.read_only_hint is True
        assert ann.destructive_hint is False
        assert ann.idempotent_hint is True
        assert ann.open_world_hint is False

    def test_runs_as_an_mcp_activity(self, claims_env):
        """Like get_claim: attributed to the session and a sign of life
        for its session claims (#73)."""
        from labctl.mcp_server import claim_sbc, get_custody

        claim_sbc(sbc_name="test-sbc-1", reason="r", hold="session")
        with patch("labctl.mcp_server._heartbeat_caller_session_claims") as heartbeat:
            get_custody("test-sbc-1")
        heartbeat.assert_called_once()

    def test_result_about_held_board_carries_claim_status(self, claims_env):
        """Through the SDK, the claim notices block follows (as get_claim)."""
        import anyio

        from labctl.mcp_server import claim_sbc, mcp

        claim_sbc(sbc_name="test-sbc-1", reason="r")
        result = anyio.run(mcp.call_tool, "get_custody", {"sbc_name": "test-sbc-1"})
        assert not result.is_error, result
        assert json.loads(result.content[0].text)["sbc_name"] == "test-sbc-1"
        notices = json.loads(result.content[1].text)
        assert "test-sbc-1" in notices["claim_status"]


class TestMcpCustodyDocstrings:
    """#85: the docstrings say custody reports recorded activity only."""

    @pytest.mark.parametrize("tool", ["claim_sbc", "release_sbc", "get_custody"])
    def test_recorded_activity_caveat(self, tool):
        import anyio

        from labctl.mcp_server import mcp

        [description] = [
            t.description for t in anyio.run(mcp.list_tools) if t.name == tool
        ]
        text = " ".join(description.split())
        assert "only activity recorded through labctl" in text
        for part in ("SSH to the board's OS", "direct ser2net", "at the bench"):
            assert part in text, (tool, part)
        assert "fingerprint" in text

    @pytest.mark.parametrize(
        "tool,args",
        [
            ("claim_sbc", ["custody_id"]),
            (
                "release_sbc",
                ["summary", "functional_state", "functional", "fingerprint"],
            ),
            ("get_custody", ["custody_id", "since"]),
        ],
    )
    def test_new_arguments_described(self, tool, args):
        from labctl import mcp_server

        doc = getattr(mcp_server, tool).__doc__
        for arg in args:
            assert f"{arg}:" in doc, (tool, arg)


class _MeteringPlug:
    """A controller whose plug meters power, returning one fixed reading
    (or raising ``error``)."""

    def __init__(self, error=None, watts=6.023):
        from labctl.power.base import PowerReading

        self.error = error
        self.reads = 0
        self.reading = PowerReading(
            watts=watts,
            volts=119.627,
            amps=0.082,
            measured_at=datetime(2026, 12, 7, 6, 30, tzinfo=timezone.utc),
            outlet_on=True,
        )

    def read_power(self):
        self.reads += 1
        if self.error is not None:
            raise self.error
        return self.reading


def _register_metering_plug():
    from labctl.power.base import PowerMeter

    PowerMeter.register(_MeteringPlug)


_register_metering_plug()


class TestMcpPowerRead:
    """power_read (#94): one reading at the board's plug outlet."""

    def _read(self, sbc_name="test-sbc-1", plug=None):
        from labctl.mcp_server import power_read

        plug = plug or _MeteringPlug()
        with patch("labctl.power.base.PowerController.from_plug", return_value=plug):
            return json.loads(power_read(sbc_name=sbc_name)), plug

    def test_returns_the_reading(self, mock_manager):
        data, plug = self._read()

        assert plug.reads == 1
        assert data["sbc_name"] == "test-sbc-1"
        assert data["watts"] == 6.023
        assert data["volts"] == 119.627
        assert data["amps"] == 0.082
        assert data["outlet_on"] is True
        assert data["measured_at"] == "2026-12-07T06:30:00.000000Z"
        assert data["plug"] == {
            "type": "tasmota",
            "address": "192.168.1.200",
            "index": 1,
        }
        assert "outlet_shared_with" not in data

    def test_server_time_is_labctls_clock_now(self, mock_manager):
        from labctl.core import timeutil

        before = timeutil.now()
        data, _ = self._read()

        server_time = timeutil.from_db(data["server_time"])
        assert before <= server_time <= timeutil.now()

    def test_names_boards_sharing_the_outlet(self, mock_manager):
        other = mock_manager.get_sbc_by_name("test-sbc-2")
        mock_manager.assign_power_plug(
            sbc_id=other.id, plug_type=PlugType.TASMOTA, address="192.168.1.200"
        )

        data, _ = self._read()

        assert data["outlet_shared_with"] == ["test-sbc-2"]

    def test_unknown_board(self, mock_manager):
        data, plug = self._read("nope")

        assert data["error"] == "sbc_not_found"
        assert plug.reads == 0

    def test_board_without_a_plug(self, mock_manager):
        data, plug = self._read("test-sbc-2")

        assert data["error"] == "no_power_plug"
        assert plug.reads == 0

    def test_plug_type_without_metering(self, mock_manager):
        """A controller that isn't a PowerMeter (Tasmota today)."""
        from labctl.power.tasmota import TasmotaController

        data, _ = self._read(plug=TasmotaController("192.168.1.200"))

        assert data["error"] == "not_metering"
        assert "can't read power from tasmota plugs" in data["message"]

    def test_device_without_a_meter(self, mock_manager):
        from labctl.power.base import MeteringNotSupportedError

        error = MeteringNotSupportedError("The Kasa device has no energy meter")
        data, _ = self._read(plug=_MeteringPlug(error=error))

        assert data["error"] == "not_metering"
        assert "no energy meter" in data["message"]

    def test_read_failure(self, mock_manager):
        error = RuntimeError("Kasa read_power failed after 3 attempts")
        data, _ = self._read(plug=_MeteringPlug(error=error))

        assert data["error"] == "read_failed"
        assert "after 3 attempts" in data["message"]

    def test_records_no_activity(self, mock_manager):
        def count():
            rows = mock_manager.db.execute("SELECT COUNT(*) AS n FROM audit_log")
            return rows[0]["n"]

        before = count()
        self._read()
        assert count() == before

    def test_not_refused_by_someone_elses_claim(self, claims_env):
        claims_env.claim_sbc(
            sbc_name="test-sbc-1",
            agent_name="other",
            session_id="other-session",
            session_kind="cli",
            duration_seconds=600,
            reason="holding",
        )

        data, plug = self._read()

        assert plug.reads == 1
        assert data["watts"] == 6.023

    def test_annotated_read_only(self):
        from labctl.mcp_server import TOOL_ANNOTATIONS

        ann = TOOL_ANNOTATIONS["power_read"]
        assert ann.read_only_hint is True
        assert ann.destructive_hint is False
        assert ann.open_world_hint is True

    def test_unknown_plug_type(self, mock_manager):
        from labctl.mcp_server import power_read

        with patch(
            "labctl.power.base.PowerController.from_plug",
            side_effect=ValueError("Unsupported plug type: zigbee"),
        ):
            data = json.loads(power_read(sbc_name="test-sbc-1"))

        assert data["error"] == "not_metering"
        assert "zigbee" in data["message"]

    def test_missing_extra(self, mock_manager):
        from labctl.extras import MissingExtraError

        data, _ = self._read(plug=_MeteringPlug(error=MissingExtraError("kasa")))

        assert data["error"] == "missing_extra"
        assert "kasa" in data["message"]

    def test_unexpected_failure_is_structured(self, mock_manager):
        data, _ = self._read(plug=_MeteringPlug(error=KeyError("system")))

        assert data["error"] == "internal_error"


class TestPowerReadingErrorCodes:
    """labctl.power.metering.error_code: one mapping for every surface."""

    @pytest.mark.parametrize(
        "make_error, expected",
        [
            (lambda m: m.NoPowerPlugError("x"), ("no_power_plug", 400)),
            (lambda m: m.MeteringNotSupportedError("x"), ("not_metering", 409)),
            (lambda m: m.MissingExtraError("kasa"), ("missing_extra", 500)),
            (
                lambda m: m.BrokenExtraError("kasa", ImportError("x")),
                ("missing_extra", 500),
            ),
            (lambda m: m.PowerReadError("x"), ("read_failed", 502)),
            # labctl's own faults aren't blamed on the plug
            (lambda m: RuntimeError("x"), ("internal_error", 500)),
            (lambda m: ValueError("x"), ("internal_error", 500)),
            (lambda m: KeyError("x"), ("internal_error", 500)),
        ],
    )
    def test_codes(self, make_error, expected):
        from labctl.power import metering

        assert metering.error_code(make_error(metering)) == expected

    def test_only_the_hardware_read_is_read_failed(self, mock_manager):
        """A plug's RuntimeError is read_failed; a database fault in the
        sharers lookup is internal_error, and is hit before the plug is
        read (#102 review 6)."""
        from labctl.power import metering

        sbc = mock_manager.get_sbc_by_name("test-sbc-1")
        plug = _MeteringPlug(error=RuntimeError("no answer"))
        with patch("labctl.power.base.PowerController.from_plug", return_value=plug):
            with pytest.raises(metering.PowerReadError) as failed:
                metering.read_sbc_power(mock_manager, sbc)
        assert metering.error_code(failed.value) == ("read_failed", 502)

        plug = _MeteringPlug()
        with (
            patch("labctl.power.base.PowerController.from_plug", return_value=plug),
            patch.object(
                mock_manager,
                "sbcs_sharing_hardware",
                side_effect=RuntimeError("database is locked"),
            ),
        ):
            with pytest.raises(RuntimeError) as locked:
                metering.read_sbc_power(mock_manager, sbc)
        assert metering.error_code(locked.value) == ("internal_error", 500)
        assert plug.reads == 0


class TestPowerReadSkipsTheHardwareLock:
    """power_read doesn't queue behind other MCP hardware calls (D017)."""

    def test_runs_while_another_tool_holds_the_lock(self, mock_manager):
        import threading

        from labctl.mcp_server import _HARDWARE_LOCK, power_read

        done = threading.Event()
        results = []

        def read():
            plug = _MeteringPlug()
            with patch(
                "labctl.power.base.PowerController.from_plug", return_value=plug
            ):
                results.append(json.loads(power_read(sbc_name="test-sbc-1")))
            done.set()

        with _HARDWARE_LOCK:  # a long boot_test on another board
            t = threading.Thread(target=read)
            t.start()
            assert done.wait(5), "power_read waited for the hardware lock"
        t.join()
        assert results[0]["watts"] == 6.023

    def test_still_runs_as_an_mcp_activity(self, claims_env):
        """Attributed to the session and a sign of life for its session
        claims, as every tool is."""
        from labctl.mcp_server import claim_sbc, power_read

        claim_sbc(sbc_name="test-sbc-1", reason="r", hold="session")
        with (
            patch("labctl.mcp_server._heartbeat_caller_session_claims") as heartbeat,
            patch(
                "labctl.power.base.PowerController.from_plug",
                return_value=_MeteringPlug(),
            ),
        ):
            power_read(sbc_name="test-sbc-1")
        heartbeat.assert_called_once()

    def test_only_listed_read_only_tools_skip_the_lock(self):
        """Every other registered tool takes the lock: pin the set."""
        import anyio

        import labctl.mcp_server as server

        unlocked = {
            t.name
            for t in anyio.run(server.mcp.list_tools)
            if getattr(getattr(server, t.name), "labctl_unlocked_read", False)
        }
        assert (
            unlocked
            == {
                "power_read",
                "power_samples",
                "power_watch",
                "boot_test_status",
                "boot_test_stop",
                "serial_capture_status",
                "serial_capture_stop",
            }
            == set(server._UNLOCKED_READ_TOOLS)
        )

    @pytest.mark.parametrize("name", ["power_on", "power_off", "get_claim"])
    def test_decorator_refuses_other_tools(self, name):
        from labctl.mcp_server import _with_mcp_read_activity

        def tool():
            pass

        tool.__name__ = name
        with pytest.raises(ValueError, match="must run under the hardware lock"):
            _with_mcp_read_activity(tool)


class TestMcpPowerSamples:
    """power_samples (#94 part 2): a board's stored readings over a window."""

    def _fill(self, manager, sbc_name="test-sbc-1", watts=4.0, seconds=10):
        from datetime import timedelta

        from labctl.core import timeutil
        from labctl.power.base import PowerReading
        from labctl.power.samples import insert_samples

        now = timeutil.now()
        sbc = manager.get_sbc_by_name(sbc_name)
        insert_samples(
            manager.db,
            [
                (sbc.id, PowerReading(watts, 120.0, 0.03, now - timedelta(seconds=s)))
                for s in range(seconds + 1)
            ],
        )
        return now

    def test_returns_the_window(self, mock_manager):
        from datetime import timedelta

        from labctl.core import timeutil
        from labctl.mcp_server import power_samples
        from labctl.power.samples import write_heartbeat

        newest = self._fill(mock_manager)
        write_heartbeat(mock_manager.db, timeutil.now(), {})

        data = json.loads(
            power_samples(
                sbc_name="test-sbc-1",
                since=timeutil.iso(newest - timedelta(seconds=10)),
                until=timeutil.iso(newest),
            )
        )

        assert data["sbc_name"] == "test-sbc-1"
        assert data["energy_joules"] == pytest.approx(40.0, abs=0.01)
        assert data["mean_watts"] == 4.0
        assert data["coverage"] == 1.0
        assert data["poller"]["running"] is True
        assert "samples" not in data

    @staticmethod
    def _since() -> str:
        """An hour ago: a valid window whatever today is (a fixed date
        falls outside the 7-day limit a week after it was written)."""
        from datetime import timedelta

        from labctl.core import timeutil

        return timeutil.iso(timeutil.now() - timedelta(hours=1))

    def test_no_poller_and_no_readings(self, mock_manager):
        from labctl.mcp_server import power_samples

        data = json.loads(power_samples(sbc_name="test-sbc-1", since=self._since()))

        assert data["error"] == "no_poller"
        assert "no power poller running" in data["message"]

    @pytest.mark.parametrize(
        "since, until",
        [("yesterday", None), ("2026-12-08T01:00:00Z", "2026-12-08T00:00:00Z")],
    )
    def test_invalid_window(self, mock_manager, since, until):
        from labctl.mcp_server import power_samples

        data = json.loads(
            power_samples(sbc_name="test-sbc-1", since=since, until=until)
        )

        assert data["error"] == "invalid_window"

    def test_unknown_board(self, mock_manager):
        from labctl.mcp_server import power_samples

        data = json.loads(power_samples(sbc_name="nope", since=self._since()))

        assert data["error"] == "sbc_not_found"

    def test_records_no_activity(self, mock_manager):
        from labctl.mcp_server import power_samples

        def count():
            return mock_manager.db.execute_one("SELECT COUNT(*) AS n FROM audit_log")[
                "n"
            ]

        before = count()
        power_samples(sbc_name="test-sbc-1", since=self._since())
        assert count() == before

    def test_not_refused_for_another_holders_claim(self, claims_env):
        from labctl.mcp_server import power_samples

        claims_env.claim_sbc(
            "test-sbc-1", "someone-else", "other-session", "mcp-stdio", 1800, "r"
        )

        data = json.loads(power_samples(sbc_name="test-sbc-1", since=self._since()))

        assert data["error"] == "no_poller"  # answered, not refused


class TestMcpPowerWatch:
    """power_watch (#94 part 2): sample a board's outlet faster."""

    def test_watch_and_stop(self, claims_env):
        from labctl.mcp_server import power_watch

        started = json.loads(power_watch(sbc_name="test-sbc-1", minutes=5))
        stopped = json.loads(power_watch(sbc_name="test-sbc-1", minutes=0))

        assert started["watching"] is True
        assert "no power poller running" in started["warning"]
        assert stopped["watching"] is False
        assert stopped["stopped"] == 1
        rows = claims_env.db.execute(
            "SELECT action, actor, agent FROM audit_log"
            " WHERE action LIKE 'power_%' ORDER BY id"
        )
        assert [r["action"] for r in rows] == ["power_watch", "power_unwatch"]
        assert rows[0]["agent"] == "test-agent"
        watch = claims_env.db.execute_one("SELECT requested_by FROM power_watches")
        assert watch["requested_by"] == rows[0]["actor"]

    def test_not_refused_for_another_holders_claim(self, claims_env):
        from labctl.mcp_server import power_watch

        claims_env.claim_sbc(
            "test-sbc-1", "someone-else", "other-session", "mcp-stdio", 1800, "r"
        )

        assert json.loads(power_watch(sbc_name="test-sbc-1", minutes=5))["watching"]

    def test_minutes_capped_by_config(self, claims_env):
        from labctl.mcp_server import _get_config, power_watch

        _get_config().power_sampling.max_watch_minutes = 15

        data = json.loads(power_watch(sbc_name="test-sbc-1", minutes=60))

        assert "at most 15 minutes" in data["note"]

    def test_invalid_minutes(self, claims_env):
        from labctl.mcp_server import power_watch

        data = json.loads(power_watch(sbc_name="test-sbc-1", minutes=-3))

        assert data["error"] == "invalid_window"

    def test_unknown_board(self, claims_env):
        from labctl.mcp_server import power_watch

        assert json.loads(power_watch(sbc_name="nope"))["error"] == "sbc_not_found"

    def test_does_not_wait_for_the_hardware_lock(self, claims_env):
        """#107 review: called just before a workload, it mustn't queue
        behind another board's boot_test."""
        import threading

        from labctl.mcp_server import _HARDWARE_LOCK, power_watch

        done = threading.Event()

        def watch():
            power_watch(sbc_name="test-sbc-1", minutes=5)
            done.set()

        with _HARDWARE_LOCK:
            t = threading.Thread(target=watch)
            t.start()
            assert done.wait(5), "power_watch waited for the hardware lock"
        t.join()
