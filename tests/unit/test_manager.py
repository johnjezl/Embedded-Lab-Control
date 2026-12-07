"""Unit tests for resource manager."""

import time
from pathlib import Path

import pytest

from labctl.core.manager import get_manager
from labctl.core.models import (
    AddressType,
    ClaimActor,
    ClaimConflict,
    ClaimNotFoundError,
    NotClaimantError,
    PlugType,
    PortType,
    ReleaseReason,
    Status,
    UnknownSBCError,
)


@pytest.fixture
def manager(tmp_path):
    """Create a resource manager with test database."""
    db_path = tmp_path / "test.db"
    return get_manager(db_path)


class TestSBCOperations:
    """Tests for SBC CRUD operations."""

    def test_create_sbc(self, manager):
        """Test creating an SBC."""
        sbc = manager.create_sbc(
            name="test-sbc",
            project="test-project",
            description="Test description",
        )

        assert sbc.id is not None
        assert sbc.name == "test-sbc"
        assert sbc.project == "test-project"
        assert sbc.description == "Test description"
        assert sbc.status == Status.UNKNOWN

    def test_create_sbc_duplicate_name_fails(self, manager):
        """Test creating SBC with duplicate name fails."""
        manager.create_sbc(name="unique-name")

        with pytest.raises(ValueError, match="already exists"):
            manager.create_sbc(name="unique-name")

    def test_get_sbc_by_id(self, manager):
        """Test getting SBC by ID."""
        created = manager.create_sbc(name="by-id-test")
        fetched = manager.get_sbc(created.id)

        assert fetched is not None
        assert fetched.name == "by-id-test"

    def test_get_sbc_by_name(self, manager):
        """Test getting SBC by name."""
        manager.create_sbc(name="by-name-test", project="proj")
        fetched = manager.get_sbc_by_name("by-name-test")

        assert fetched is not None
        assert fetched.project == "proj"

    def test_get_nonexistent_sbc(self, manager):
        """Test getting non-existent SBC returns None."""
        assert manager.get_sbc(999) is None
        assert manager.get_sbc_by_name("nonexistent") is None

    def test_list_sbcs(self, manager):
        """Test listing SBCs."""
        manager.create_sbc(name="sbc1", project="proj1")
        manager.create_sbc(name="sbc2", project="proj2")
        manager.create_sbc(name="sbc3", project="proj1")

        all_sbcs = manager.list_sbcs()
        assert len(all_sbcs) == 3

        proj1_sbcs = manager.list_sbcs(project="proj1")
        assert len(proj1_sbcs) == 2

    def test_list_sbcs_batches_relation_queries(self, manager, monkeypatch):
        """Test listing SBCs avoids per-SBC relation lookups."""
        sbc1 = manager.create_sbc(name="batch-sbc-1", project="proj")
        sbc2 = manager.create_sbc(name="batch-sbc-2", project="proj")
        dev = manager.create_serial_device(name="batch-serial", usb_path="1-2.3")
        manager.assign_serial_port(sbc1.id, PortType.CONSOLE, "/dev/ttyUSB0")
        manager.assign_serial_port(
            sbc2.id,
            PortType.DEBUG,
            "/dev/ttyUSB1",
            serial_device_id=dev.id,
        )
        manager.set_network_address(sbc1.id, AddressType.ETHERNET, "192.168.1.10")
        manager.assign_power_plug(sbc1.id, PlugType.TASMOTA, "plug-a")
        sdwire = manager.create_sdwire_device(name="batch-sdwire", serial_number="sw-1")
        manager.assign_sdwire(sbc2.id, sdwire.id)

        execute_calls = []
        execute_one_calls = []
        original_execute = manager.db.execute
        original_execute_one = manager.db.execute_one

        def tracked_execute(sql, params=()):
            execute_calls.append(" ".join(sql.split()))
            return original_execute(sql, params)

        def tracked_execute_one(sql, params=()):
            execute_one_calls.append(" ".join(sql.split()))
            return original_execute_one(sql, params)

        monkeypatch.setattr(manager.db, "execute", tracked_execute)
        monkeypatch.setattr(manager.db, "execute_one", tracked_execute_one)

        sbcs = manager.list_sbcs(project="proj")

        assert len(sbcs) == 2
        assert len(execute_calls) == 6
        assert execute_one_calls == []

    def test_update_sbc(self, manager):
        """Test updating SBC."""
        sbc = manager.create_sbc(name="update-test")

        updated = manager.update_sbc(
            sbc.id,
            project="new-project",
            status=Status.ONLINE,
        )

        assert updated.project == "new-project"
        assert updated.status == Status.ONLINE

    def test_update_sbc_sets_cycle_delay(self, manager):
        """Setting cycle_delay persists a positive float to the row."""
        sbc = manager.create_sbc(name="cycle-set")

        updated = manager.update_sbc(sbc.id, power_cycle_delay_seconds=5.0)

        assert updated.power_cycle_delay_seconds == 5.0

    def test_update_sbc_clears_cycle_delay_with_negative_sentinel(self, manager):
        """A negative value clears the per-SBC override back to NULL."""
        sbc = manager.create_sbc(name="cycle-clear")
        manager.update_sbc(sbc.id, power_cycle_delay_seconds=7.5)
        assert manager.get_sbc(sbc.id).power_cycle_delay_seconds == 7.5

        cleared = manager.update_sbc(sbc.id, power_cycle_delay_seconds=-1.0)

        assert cleared.power_cycle_delay_seconds is None

    @pytest.mark.parametrize(
        "bad",
        [86400.5, 1e9, float("nan"), float("-nan"), float("inf"), float("-inf")],
    )
    def test_update_sbc_refuses_a_cycle_delay_no_power_cycle_accepts(
        self, manager, bad
    ):
        """The stored delay is a power cycle's default and floor: one out of
        range would make every cycle of the board fail. Nothing is written,
        including the other fields of the same call."""
        sbc = manager.create_sbc(name="cycle-bad")
        manager.update_sbc(sbc.id, power_cycle_delay_seconds=6.0)

        with pytest.raises(ValueError, match="0 to 86400"):
            manager.update_sbc(sbc.id, project="changed", power_cycle_delay_seconds=bad)

        after = manager.get_sbc(sbc.id)
        assert after.power_cycle_delay_seconds == 6.0
        assert after.project != "changed"

    def test_update_sbc_minus_zero_clears_the_cycle_delay(self, manager):
        """`--cycle-delay -0` is negative to the user: it clears."""
        sbc = manager.create_sbc(name="cycle-minus-zero")
        manager.update_sbc(sbc.id, power_cycle_delay_seconds=6.0)
        cleared = manager.update_sbc(sbc.id, power_cycle_delay_seconds=-0.0)
        assert cleared.power_cycle_delay_seconds is None

    def test_update_sbc_accepts_the_cycle_delay_limit(self, manager):
        sbc = manager.create_sbc(name="cycle-max")
        updated = manager.update_sbc(sbc.id, power_cycle_delay_seconds=86400)
        assert updated.power_cycle_delay_seconds == 86400.0

    def test_update_sbc_audit_detail_lists_changed_fields(self, manager):
        """Audit detail string names the fields that changed."""
        sbc = manager.create_sbc(name="audit-detail")

        manager.update_sbc(sbc.id, project="newproj", power_cycle_delay_seconds=4.0)

        rows = manager.db.execute(
            "SELECT details FROM audit_log "
            "WHERE entity_type='sbc' AND action='update' "
            "ORDER BY id DESC LIMIT 1"
        )
        assert rows, "expected an update audit row"
        detail = rows[0]["details"]
        assert "project='newproj'" in detail
        assert "cycle_delay=4.0s" in detail

    def test_delete_sbc(self, manager):
        """Test deleting SBC."""
        sbc = manager.create_sbc(name="delete-test")

        result = manager.delete_sbc(sbc.id)
        assert result is True

        assert manager.get_sbc(sbc.id) is None

    def test_delete_nonexistent_sbc(self, manager):
        """Test deleting non-existent SBC returns False."""
        assert manager.delete_sbc(999) is False


class TestSerialDeviceOperations:
    """Tests for serial device CRUD operations."""

    def test_create_serial_device(self, manager):
        """Test creating a serial device."""
        device = manager.create_serial_device(
            name="usb-ftdi-1",
            usb_path="1-10.1.3",
            vendor="FTDI",
            model="FT232R",
            serial_number="A12345",
        )

        assert device.id is not None
        assert device.name == "usb-ftdi-1"
        assert device.usb_path == "1-10.1.3"
        assert device.vendor == "FTDI"
        assert device.model == "FT232R"
        assert device.serial_number == "A12345"
        assert device.created_at is not None

    def test_create_serial_device_minimal(self, manager):
        """Test creating a serial device with only required fields."""
        device = manager.create_serial_device(
            name="minimal-adapter",
            usb_path="2-1.4",
        )

        assert device.id is not None
        assert device.name == "minimal-adapter"
        assert device.usb_path == "2-1.4"
        assert device.vendor is None
        assert device.model is None
        assert device.serial_number is None

    def test_get_serial_device_by_id(self, manager):
        """Test getting serial device by ID."""
        created = manager.create_serial_device(
            name="by-id-device",
            usb_path="1-2.3",
        )
        fetched = manager.get_serial_device(created.id)

        assert fetched is not None
        assert fetched.name == "by-id-device"
        assert fetched.usb_path == "1-2.3"

    def test_get_serial_device_nonexistent(self, manager):
        """Test getting non-existent serial device returns None."""
        assert manager.get_serial_device(999) is None

    def test_get_serial_device_by_name(self, manager):
        """Test getting serial device by name."""
        manager.create_serial_device(
            name="named-device",
            usb_path="3-1.2",
            vendor="Prolific",
        )
        fetched = manager.get_serial_device_by_name("named-device")

        assert fetched is not None
        assert fetched.vendor == "Prolific"

    def test_get_serial_device_by_name_nonexistent(self, manager):
        """Test getting non-existent serial device by name returns None."""
        assert manager.get_serial_device_by_name("no-such-device") is None

    def test_list_serial_devices(self, manager):
        """Test listing all serial devices."""
        manager.create_serial_device(name="dev-a", usb_path="1-1.1")
        manager.create_serial_device(name="dev-b", usb_path="1-1.2")
        manager.create_serial_device(name="dev-c", usb_path="1-1.3")

        devices = manager.list_serial_devices()
        assert len(devices) == 3
        # Should be ordered by name
        names = [d.name for d in devices]
        assert names == ["dev-a", "dev-b", "dev-c"]

    def test_list_serial_devices_empty(self, manager):
        """Test listing serial devices when none exist."""
        devices = manager.list_serial_devices()
        assert devices == []

    def test_rename_serial_device(self, manager):
        """Test renaming a serial device."""
        device = manager.create_serial_device(
            name="old-name",
            usb_path="1-5.1",
        )
        renamed = manager.rename_serial_device(device.id, "new-name")

        assert renamed is not None
        assert renamed.name == "new-name"
        assert renamed.usb_path == "1-5.1"  # Other fields unchanged

        # Old name should not resolve
        assert manager.get_serial_device_by_name("old-name") is None
        # New name should resolve
        assert manager.get_serial_device_by_name("new-name") is not None

    def test_rename_serial_device_nonexistent(self, manager):
        """Test renaming non-existent device returns None."""
        assert manager.rename_serial_device(999, "any-name") is None

    def test_delete_serial_device(self, manager):
        """Test deleting a serial device."""
        device = manager.create_serial_device(
            name="delete-me",
            usb_path="1-6.1",
        )
        result = manager.delete_serial_device(device.id)
        assert result is True
        assert manager.get_serial_device(device.id) is None

    def test_delete_serial_device_nonexistent(self, manager):
        """Test deleting non-existent device returns False."""
        assert manager.delete_serial_device(999) is False

    def test_delete_serial_device_fails_if_in_use(self, manager):
        """Test that deleting a device assigned to a port raises ValueError."""
        sbc = manager.create_sbc(name="sbc-with-device")
        device = manager.create_serial_device(
            name="in-use-device",
            usb_path="1-7.1",
        )

        # Assign port referencing this device
        manager.assign_serial_port(
            sbc_id=sbc.id,
            port_type=PortType.CONSOLE,
            device_path="/dev/lab/in-use-device",
            serial_device_id=device.id,
        )

        with pytest.raises(ValueError, match="still assigned"):
            manager.delete_serial_device(device.id)

        # Device should still exist
        assert manager.get_serial_device(device.id) is not None


class TestSerialPortOperations:
    """Tests for serial port operations."""

    def test_assign_serial_port(self, manager):
        """Test assigning serial port."""
        sbc = manager.create_sbc(name="port-test")

        port = manager.assign_serial_port(
            sbc_id=sbc.id,
            port_type=PortType.CONSOLE,
            device_path="/dev/lab/test",
            tcp_port=5000,
            baud_rate=9600,
        )

        assert port.sbc_id == sbc.id
        assert port.port_type == PortType.CONSOLE
        assert port.device_path == "/dev/lab/test"
        assert port.tcp_port == 5000
        assert port.baud_rate == 9600

    def test_assign_port_auto_tcp(self, manager):
        """Test auto-assignment of TCP port."""
        sbc = manager.create_sbc(name="auto-tcp-test")

        port = manager.assign_serial_port(
            sbc_id=sbc.id,
            port_type=PortType.CONSOLE,
            device_path="/dev/lab/test",
        )

        assert port.tcp_port == 4000  # Base port

    def test_assign_port_auto_tcp_from_base(self, manager):
        """serial.base_tcp_port sets where auto-assignment starts; ports
        already above it continue from the highest in use."""
        manager.base_tcp_port = 6000
        a = manager.create_sbc(name="base-a")
        b = manager.create_sbc(name="base-b")
        c = manager.create_sbc(name="base-c")

        port = manager.assign_serial_port(a.id, PortType.CONSOLE, "/dev/lab/a")
        assert port.tcp_port == 6000
        port = manager.assign_serial_port(b.id, PortType.CONSOLE, "/dev/lab/b")
        assert port.tcp_port == 6001
        # A lower base doesn't reuse ports below the highest in use.
        manager.base_tcp_port = 4000
        port = manager.assign_serial_port(c.id, PortType.CONSOLE, "/dev/lab/c")
        assert port.tcp_port == 6002

    def test_assign_port_auto_tcp_raised_base(self, manager):
        """Raising the base skips past existing lower ports."""
        a = manager.create_sbc(name="raise-a")
        b = manager.create_sbc(name="raise-b")
        manager.assign_serial_port(a.id, PortType.CONSOLE, "/dev/lab/a")
        manager.base_tcp_port = 7000
        port = manager.assign_serial_port(b.id, PortType.CONSOLE, "/dev/lab/b")
        assert port.tcp_port == 7000

    def test_assign_port_replaces_existing(self, manager):
        """Test assigning port replaces existing assignment."""
        sbc = manager.create_sbc(name="replace-test")

        manager.assign_serial_port(sbc.id, PortType.CONSOLE, "/dev/old")
        manager.assign_serial_port(sbc.id, PortType.CONSOLE, "/dev/new")

        sbc = manager.get_sbc(sbc.id)
        assert len(sbc.serial_ports) == 1
        assert sbc.serial_ports[0].device_path == "/dev/new"

    def test_remove_serial_port(self, manager):
        """Test removing serial port."""
        sbc = manager.create_sbc(name="remove-port-test")
        manager.assign_serial_port(sbc.id, PortType.CONSOLE, "/dev/test")

        result = manager.remove_serial_port(sbc.id, PortType.CONSOLE)
        assert result is True

        sbc = manager.get_sbc(sbc.id)
        assert len(sbc.serial_ports) == 0

    def test_list_serial_ports(self, manager):
        """Test listing all serial ports."""
        sbc1 = manager.create_sbc(name="sbc1")
        sbc2 = manager.create_sbc(name="sbc2")

        manager.assign_serial_port(sbc1.id, PortType.CONSOLE, "/dev/lab/sbc1")
        manager.assign_serial_port(sbc2.id, PortType.CONSOLE, "/dev/lab/sbc2")

        ports = manager.list_serial_ports()
        assert len(ports) == 2

    def test_assign_serial_port_with_alias(self, manager):
        """Test assigning serial port with an alias."""
        sbc = manager.create_sbc(name="alias-test")

        port = manager.assign_serial_port(
            sbc_id=sbc.id,
            port_type=PortType.CONSOLE,
            device_path="/dev/lab/alias-test",
            alias="my-console",
        )

        assert port.alias == "my-console"

    def test_assign_serial_port_with_serial_device_id(self, manager):
        """Test assigning serial port linked to a serial device."""
        sbc = manager.create_sbc(name="device-link-test")
        device = manager.create_serial_device(
            name="ftdi-adapter",
            usb_path="1-3.2",
            vendor="FTDI",
        )

        port = manager.assign_serial_port(
            sbc_id=sbc.id,
            port_type=PortType.CONSOLE,
            device_path="/dev/lab/ftdi-adapter",
            serial_device_id=device.id,
        )

        assert port.serial_device_id == device.id

    def test_assign_serial_port_with_alias_and_device(self, manager):
        """Test assigning serial port with both alias and serial device."""
        sbc = manager.create_sbc(name="both-test")
        device = manager.create_serial_device(
            name="cp2102-adapter",
            usb_path="2-4.1",
        )

        port = manager.assign_serial_port(
            sbc_id=sbc.id,
            port_type=PortType.DEBUG,
            device_path="/dev/lab/cp2102",
            alias="debug-port",
            serial_device_id=device.id,
        )

        assert port.alias == "debug-port"
        assert port.serial_device_id == device.id

    def test_assign_auto_resolves_serial_device_id_from_path(self, manager):
        """Regression: callers that only pass /dev/lab/<name> should still
        get the FK populated so `labctl serial list` shows assignments."""
        sbc = manager.create_sbc(name="auto-resolve-sbc")
        device = manager.create_serial_device(
            name="port-auto-1",
            usb_path="1-9.9",
        )

        port = manager.assign_serial_port(
            sbc_id=sbc.id,
            port_type=PortType.CONSOLE,
            device_path="/dev/lab/port-auto-1",
            alias="auto-resolve-console",
            # Intentionally omit serial_device_id — the manager should
            # resolve it from device_path.
        )

        assert port.serial_device_id == device.id

    def test_assign_leaves_fk_null_for_paths_outside_dev_lab(self, manager):
        """Paths like /dev/ttyUSB0 don't follow the two-tier convention;
        leave FK NULL rather than guessing."""
        sbc = manager.create_sbc(name="raw-path-sbc")

        port = manager.assign_serial_port(
            sbc_id=sbc.id,
            port_type=PortType.CONSOLE,
            device_path="/dev/ttyUSB0",
        )

        assert port.serial_device_id is None

    def test_repair_serial_port_links_dry_run(self, manager):
        """Dry-run returns the plan without writing."""
        sbc = manager.create_sbc(name="repair-sbc")
        device = manager.create_serial_device(
            name="port-repair-1",
            usb_path="5-5.5",
        )
        # Simulate a pre-fix orphan row by manually NULL-ing the FK.
        port = manager.assign_serial_port(
            sbc_id=sbc.id,
            port_type=PortType.CONSOLE,
            device_path="/dev/lab/port-repair-1",
        )
        manager.db.execute_modify(
            "UPDATE serial_ports SET serial_device_id = NULL WHERE id = ?",
            (port.id,),
        )

        results = manager.repair_serial_port_links(apply=False)

        assert len(results) == 1
        assert results[0]["status"] == "repaired"
        assert results[0]["resolved_device_id"] == device.id
        assert results[0]["resolved_name"] == "port-repair-1"

        # Dry-run MUST not write.
        row = manager.db.execute_one(
            "SELECT serial_device_id FROM serial_ports WHERE id = ?",
            (port.id,),
        )
        assert row["serial_device_id"] is None

    def test_repair_serial_port_links_apply(self, manager):
        """--apply writes the resolved FK back."""
        sbc = manager.create_sbc(name="repair-apply-sbc")
        device = manager.create_serial_device(
            name="port-repair-2",
            usb_path="5-5.6",
        )
        port = manager.assign_serial_port(
            sbc_id=sbc.id,
            port_type=PortType.CONSOLE,
            device_path="/dev/lab/port-repair-2",
        )
        manager.db.execute_modify(
            "UPDATE serial_ports SET serial_device_id = NULL WHERE id = ?",
            (port.id,),
        )

        results = manager.repair_serial_port_links(apply=True)
        assert results[0]["status"] == "applied"

        row = manager.db.execute_one(
            "SELECT serial_device_id FROM serial_ports WHERE id = ?",
            (port.id,),
        )
        assert row["serial_device_id"] == device.id

    def test_repair_reports_unresolvable_paths(self, manager):
        """A device_path that doesn't match any registered adapter is
        reported as unresolvable and left alone."""
        sbc = manager.create_sbc(name="repair-miss-sbc")
        port = manager.assign_serial_port(
            sbc_id=sbc.id,
            port_type=PortType.CONSOLE,
            device_path="/dev/lab/ghost-device",
        )
        manager.db.execute_modify(
            "UPDATE serial_ports SET serial_device_id = NULL WHERE id = ?",
            (port.id,),
        )

        results = manager.repair_serial_port_links(apply=True)
        assert len(results) == 1
        assert results[0]["status"] == "unresolvable"

    def test_alias_uniqueness_different_sbc(self, manager):
        """Test that alias must be unique across different SBCs."""
        sbc1 = manager.create_sbc(name="sbc-alias-1")
        sbc2 = manager.create_sbc(name="sbc-alias-2")

        manager.assign_serial_port(
            sbc_id=sbc1.id,
            port_type=PortType.CONSOLE,
            device_path="/dev/lab/sbc1",
            alias="shared-alias",
        )

        with pytest.raises(ValueError, match="already in use"):
            manager.assign_serial_port(
                sbc_id=sbc2.id,
                port_type=PortType.CONSOLE,
                device_path="/dev/lab/sbc2",
                alias="shared-alias",
            )

    def test_alias_uniqueness_same_sbc_different_type(self, manager):
        """Alias must be unique even on the same SBC with a different port type."""
        sbc = manager.create_sbc(name="sbc-same-alias")

        manager.assign_serial_port(
            sbc_id=sbc.id,
            port_type=PortType.CONSOLE,
            device_path="/dev/lab/con",
            alias="dup-alias",
        )

        with pytest.raises(ValueError, match="already in use"):
            manager.assign_serial_port(
                sbc_id=sbc.id,
                port_type=PortType.DEBUG,
                device_path="/dev/lab/dbg",
                alias="dup-alias",
            )

    def test_alias_allowed_on_same_sbc_same_type_reassign(self, manager):
        """Re-assigning the same sbc/port_type with the same alias works (upsert)."""
        sbc = manager.create_sbc(name="sbc-reassign")

        manager.assign_serial_port(
            sbc_id=sbc.id,
            port_type=PortType.CONSOLE,
            device_path="/dev/lab/old",
            alias="reassign-alias",
        )

        # Re-assign same sbc_id + port_type: the old row is deleted first (upsert),
        # so the alias should be available again.
        port = manager.assign_serial_port(
            sbc_id=sbc.id,
            port_type=PortType.CONSOLE,
            device_path="/dev/lab/new",
            alias="reassign-alias",
        )

        assert port.device_path == "/dev/lab/new"
        assert port.alias == "reassign-alias"

    def test_assign_with_invalid_serial_device_id(self, manager):
        """Test assigning port with non-existent serial_device_id raises ValueError."""
        sbc = manager.create_sbc(name="bad-device-ref")

        with pytest.raises(ValueError, match="Serial device with ID"):
            manager.assign_serial_port(
                sbc_id=sbc.id,
                port_type=PortType.CONSOLE,
                device_path="/dev/lab/bad",
                serial_device_id=999,
            )

    def test_get_serial_port_by_alias(self, manager):
        """Test getting serial port by alias."""
        sbc = manager.create_sbc(name="find-by-alias")

        manager.assign_serial_port(
            sbc_id=sbc.id,
            port_type=PortType.CONSOLE,
            device_path="/dev/lab/find-me",
            tcp_port=4050,
            alias="find-me-alias",
        )

        port = manager.get_serial_port_by_alias("find-me-alias")
        assert port is not None
        assert port.device_path == "/dev/lab/find-me"
        assert port.tcp_port == 4050
        assert port.alias == "find-me-alias"
        assert port.sbc_id == sbc.id

    def test_get_serial_port_by_alias_nonexistent(self, manager):
        """Test getting serial port by non-existent alias returns None."""
        assert manager.get_serial_port_by_alias("no-such-alias") is None

    def test_get_serial_port_by_alias_loads_serial_device(self, manager):
        """Test that get_serial_port_by_alias loads the related serial device."""
        sbc = manager.create_sbc(name="alias-with-device")
        device = manager.create_serial_device(
            name="my-ftdi",
            usb_path="1-8.1",
            vendor="FTDI",
            model="FT232R",
        )

        manager.assign_serial_port(
            sbc_id=sbc.id,
            port_type=PortType.CONSOLE,
            device_path="/dev/lab/my-ftdi",
            alias="ftdi-console",
            serial_device_id=device.id,
        )

        port = manager.get_serial_port_by_alias("ftdi-console")
        assert port is not None
        assert port.serial_device is not None
        assert port.serial_device.name == "my-ftdi"
        assert port.serial_device.vendor == "FTDI"

    def test_list_serial_ports_loads_serial_devices(self, manager):
        """Test that list_serial_ports populates serial_device on each port."""
        sbc = manager.create_sbc(name="list-with-device")
        device = manager.create_serial_device(
            name="list-adapter",
            usb_path="1-9.1",
        )

        manager.assign_serial_port(
            sbc_id=sbc.id,
            port_type=PortType.CONSOLE,
            device_path="/dev/lab/list-adapter",
            serial_device_id=device.id,
        )

        ports = manager.list_serial_ports()
        assert len(ports) == 1
        assert ports[0].serial_device is not None
        assert ports[0].serial_device.name == "list-adapter"

    def test_sbc_relations_load_serial_device(self, manager):
        """Test that get_sbc loads serial_device on each serial port."""
        sbc = manager.create_sbc(name="relations-test")
        device = manager.create_serial_device(
            name="relation-adapter",
            usb_path="1-10.1",
        )

        manager.assign_serial_port(
            sbc_id=sbc.id,
            port_type=PortType.CONSOLE,
            device_path="/dev/lab/relation-adapter",
            serial_device_id=device.id,
        )

        loaded_sbc = manager.get_sbc(sbc.id)
        assert len(loaded_sbc.serial_ports) == 1
        assert loaded_sbc.serial_ports[0].serial_device is not None
        assert loaded_sbc.serial_ports[0].serial_device.name == "relation-adapter"


class TestNetworkAddressOperations:
    """Tests for network address operations."""

    def test_set_network_address(self, manager):
        """Test setting network address."""
        sbc = manager.create_sbc(name="network-test")

        addr = manager.set_network_address(
            sbc_id=sbc.id,
            address_type=AddressType.ETHERNET,
            ip_address="192.168.1.100",
            mac_address="aa:bb:cc:dd:ee:ff",
        )

        assert addr.ip_address == "192.168.1.100"
        assert addr.mac_address == "aa:bb:cc:dd:ee:ff"

    def test_sbc_primary_ip(self, manager):
        """Test SBC primary_ip property."""
        sbc = manager.create_sbc(name="ip-test")

        manager.set_network_address(sbc.id, AddressType.ETHERNET, "10.0.0.1")

        sbc = manager.get_sbc(sbc.id)
        assert sbc.primary_ip == "10.0.0.1"


class TestPowerPlugOperations:
    """Tests for power plug operations."""

    def test_assign_power_plug(self, manager):
        """Test assigning power plug."""
        sbc = manager.create_sbc(name="power-test")

        plug = manager.assign_power_plug(
            sbc_id=sbc.id,
            plug_type=PlugType.TASMOTA,
            address="192.168.1.50",
            plug_index=2,
        )

        assert plug.plug_type == PlugType.TASMOTA
        assert plug.address == "192.168.1.50"
        assert plug.plug_index == 2

    def test_remove_power_plug(self, manager):
        """Test removing power plug."""
        sbc = manager.create_sbc(name="remove-plug-test")
        manager.assign_power_plug(sbc.id, PlugType.TASMOTA, "192.168.1.50")

        result = manager.remove_power_plug(sbc.id)
        assert result is True

        sbc = manager.get_sbc(sbc.id)
        assert sbc.power_plug is None


class TestSDWireDeviceOperations:
    """Tests for SDWire device CRUD operations."""

    def test_create_sdwire_device(self, manager):
        """Test creating an SDWireC device."""
        device = manager.create_sdwire_device(
            name="sdwire-1",
            serial_number="bdgrd_sdwirec_522",
        )
        assert device.id is not None
        assert device.name == "sdwire-1"
        assert device.serial_number == "bdgrd_sdwirec_522"
        assert device.device_type == "sdwirec"
        assert device.created_at is not None

    def test_create_sdwire_device_duplicate_name(self, manager):
        """Test creating a device with duplicate name fails."""
        manager.create_sdwire_device(name="dup-name", serial_number="serial-1")
        with pytest.raises(Exception):
            manager.create_sdwire_device(name="dup-name", serial_number="serial-2")

    def test_create_sdwire_device_duplicate_serial(self, manager):
        """Test creating a device with duplicate serial fails."""
        manager.create_sdwire_device(name="name-1", serial_number="dup-serial")
        with pytest.raises(Exception):
            manager.create_sdwire_device(name="name-2", serial_number="dup-serial")

    def test_get_sdwire_device_by_id(self, manager):
        """Test getting an SDWire device by ID."""
        created = manager.create_sdwire_device(
            name="get-by-id", serial_number="serial-get-id"
        )
        fetched = manager.get_sdwire_device(created.id)
        assert fetched is not None
        assert fetched.name == "get-by-id"
        assert fetched.serial_number == "serial-get-id"

    def test_get_sdwire_device_nonexistent(self, manager):
        """Test getting a non-existent SDWire device returns None."""
        assert manager.get_sdwire_device(999) is None

    def test_get_sdwire_device_by_name(self, manager):
        """Test getting an SDWire device by name."""
        manager.create_sdwire_device(name="by-name", serial_number="serial-by-name")
        fetched = manager.get_sdwire_device_by_name("by-name")
        assert fetched is not None
        assert fetched.serial_number == "serial-by-name"

    def test_get_sdwire_device_by_name_nonexistent(self, manager):
        """Test getting a non-existent device by name returns None."""
        assert manager.get_sdwire_device_by_name("nope") is None

    def test_list_sdwire_devices(self, manager):
        """Test listing SDWire devices returns all, sorted by name."""
        manager.create_sdwire_device(name="z-device", serial_number="s1")
        manager.create_sdwire_device(name="a-device", serial_number="s2")
        manager.create_sdwire_device(name="m-device", serial_number="s3")

        devices = manager.list_sdwire_devices()
        assert len(devices) == 3
        assert devices[0].name == "a-device"
        assert devices[1].name == "m-device"
        assert devices[2].name == "z-device"

    def test_list_sdwire_devices_empty(self, manager):
        """Test listing returns empty list when none registered."""
        assert manager.list_sdwire_devices() == []

    def test_delete_sdwire_device(self, manager):
        """Test deleting an SDWire device."""
        device = manager.create_sdwire_device(
            name="delete-me", serial_number="s-delete"
        )
        assert manager.delete_sdwire_device(device.id) is True
        assert manager.get_sdwire_device(device.id) is None

    def test_delete_sdwire_device_nonexistent(self, manager):
        """Test deleting a non-existent device returns False."""
        assert manager.delete_sdwire_device(999) is False

    def test_delete_sdwire_device_fails_if_assigned(self, manager):
        """Test deleting a device that is assigned to an SBC raises ValueError."""
        sbc = manager.create_sbc(name="sdwire-sbc")
        device = manager.create_sdwire_device(
            name="assigned-sw", serial_number="s-assigned"
        )
        manager.assign_sdwire(sbc.id, device.id)

        with pytest.raises(ValueError, match="still assigned"):
            manager.delete_sdwire_device(device.id)


class TestSDWireAssignment:
    """Tests for SDWire assignment operations."""

    def test_assign_sdwire(self, manager):
        """Test assigning an SDWire device to an SBC."""
        sbc = manager.create_sbc(name="sw-assign-sbc")
        device = manager.create_sdwire_device(
            name="sw-assign", serial_number="s-assign"
        )

        manager.assign_sdwire(sbc.id, device.id)

        loaded = manager.get_sbc(sbc.id)
        assert loaded.sdwire is not None
        assert loaded.sdwire.name == "sw-assign"
        assert loaded.sdwire.serial_number == "s-assign"

    def test_assign_sdwire_replaces_existing(self, manager):
        """Test assigning a new SDWire replaces the existing one."""
        sbc = manager.create_sbc(name="sw-replace-sbc")
        dev1 = manager.create_sdwire_device(name="sw-old", serial_number="s-old")
        dev2 = manager.create_sdwire_device(name="sw-new", serial_number="s-new")

        manager.assign_sdwire(sbc.id, dev1.id)
        manager.assign_sdwire(sbc.id, dev2.id)

        loaded = manager.get_sbc(sbc.id)
        assert loaded.sdwire.name == "sw-new"

    def test_assign_sdwire_bad_sbc(self, manager):
        """Test assigning to non-existent SBC raises ValueError."""
        device = manager.create_sdwire_device(
            name="sw-bad-sbc", serial_number="s-bad-sbc"
        )
        with pytest.raises(ValueError, match="SBC with ID"):
            manager.assign_sdwire(999, device.id)

    def test_assign_sdwire_bad_device(self, manager):
        """Test assigning non-existent device raises ValueError."""
        sbc = manager.create_sbc(name="sw-bad-dev-sbc")
        with pytest.raises(ValueError, match="SDWire device with ID"):
            manager.assign_sdwire(sbc.id, 999)

    def test_unassign_sdwire(self, manager):
        """Test unassigning an SDWire from an SBC."""
        sbc = manager.create_sbc(name="sw-unassign-sbc")
        device = manager.create_sdwire_device(
            name="sw-unassign", serial_number="s-unassign"
        )
        manager.assign_sdwire(sbc.id, device.id)

        assert manager.unassign_sdwire(sbc.id) is True

        loaded = manager.get_sbc(sbc.id)
        assert loaded.sdwire is None

    def test_unassign_sdwire_when_none(self, manager):
        """Test unassigning returns False when no SDWire is assigned."""
        sbc = manager.create_sbc(name="sw-none-sbc")
        assert manager.unassign_sdwire(sbc.id) is False

    def test_sbc_without_sdwire(self, manager):
        """Test SBC loads with sdwire=None when not assigned."""
        sbc = manager.create_sbc(name="no-sdwire")
        loaded = manager.get_sbc(sbc.id)
        assert loaded.sdwire is None

    def test_list_sbcs_loads_sdwire(self, manager):
        """Test that list_sbcs populates sdwire on each SBC."""
        sbc = manager.create_sbc(name="list-sw-sbc")
        device = manager.create_sdwire_device(name="list-sw", serial_number="s-list")
        manager.assign_sdwire(sbc.id, device.id)

        sbcs = manager.list_sbcs()
        assert len(sbcs) == 1
        assert sbcs[0].sdwire is not None
        assert sbcs[0].sdwire.name == "list-sw"

    def test_delete_sbc_cascades_sdwire_assignment(self, manager):
        """Test deleting an SBC removes its SDWire assignment."""
        sbc = manager.create_sbc(name="cascade-sw-sbc")
        device = manager.create_sdwire_device(
            name="cascade-sw", serial_number="s-cascade"
        )
        manager.assign_sdwire(sbc.id, device.id)

        manager.delete_sbc(sbc.id)

        # Device still exists, but assignment is gone
        assert manager.get_sdwire_device_by_name("cascade-sw") is not None
        # Can now delete the device since it's unassigned
        manager.delete_sdwire_device(device.id)


class TestCascadeDelete:
    """Tests for cascade delete behavior."""

    def test_delete_sbc_removes_ports(self, manager):
        """Test deleting SBC removes associated ports."""
        sbc = manager.create_sbc(name="cascade-test")
        manager.assign_serial_port(sbc.id, PortType.CONSOLE, "/dev/test")

        manager.delete_sbc(sbc.id)

        ports = manager.list_serial_ports()
        assert len(ports) == 0


class TestStatusHistory:
    """Tests for status logging, history, and uptime."""

    def test_log_status(self, manager):
        """Test logging a status entry."""
        sbc = manager.create_sbc(name="status-sbc")
        log_id = manager.log_status(sbc.id, Status.ONLINE, "Boot complete")
        assert log_id > 0

    def test_get_status_history_by_sbc(self, manager):
        """Test retrieving status history for a specific SBC."""
        sbc = manager.create_sbc(name="hist-sbc")
        manager.log_status(sbc.id, Status.ONLINE, "Boot")
        manager.log_status(sbc.id, Status.OFFLINE, "Shutdown")

        history = manager.get_status_history(sbc_id=sbc.id)
        assert len(history) == 2
        statuses = {h["status"] for h in history}
        assert statuses == {"online", "offline"}
        assert all(h["sbc_name"] == "hist-sbc" for h in history)
        details = {h["details"] for h in history}
        assert "Boot" in details
        assert "Shutdown" in details

    def test_get_status_history_all(self, manager):
        """Test retrieving status history for all SBCs."""
        sbc1 = manager.create_sbc(name="sbc-a")
        sbc2 = manager.create_sbc(name="sbc-b")
        manager.log_status(sbc1.id, Status.ONLINE)
        manager.log_status(sbc2.id, Status.OFFLINE)

        history = manager.get_status_history()
        assert len(history) == 2
        sbc_names = {h["sbc_name"] for h in history}
        assert sbc_names == {"sbc-a", "sbc-b"}

    def test_get_status_history_limit(self, manager):
        """Test status history respects limit parameter."""
        sbc = manager.create_sbc(name="limit-sbc")
        for i in range(10):
            manager.log_status(sbc.id, Status.ONLINE, f"entry-{i}")

        history = manager.get_status_history(sbc_id=sbc.id, limit=3)
        assert len(history) == 3

    def test_get_status_history_empty(self, manager):
        """Test status history returns empty list when no entries."""
        sbc = manager.create_sbc(name="empty-sbc")
        history = manager.get_status_history(sbc_id=sbc.id)
        assert history == []

    def test_get_status_history_dict_keys(self, manager):
        """Test status history returns correct dict keys."""
        sbc = manager.create_sbc(name="keys-sbc")
        manager.log_status(sbc.id, Status.ONLINE)

        history = manager.get_status_history(sbc_id=sbc.id)
        assert len(history) == 1
        entry = history[0]
        assert "id" in entry
        assert "sbc_id" in entry
        assert "sbc_name" in entry
        assert "status" in entry
        assert "details" in entry
        assert "logged_at" in entry

    def test_get_uptime_no_history(self, manager):
        """Test uptime returns None for nonexistent SBC."""
        result = manager.get_uptime(99999)
        assert result is None

    def test_get_uptime_online(self, manager):
        """Test uptime calculation for an online SBC."""
        sbc = manager.create_sbc(name="uptime-sbc")
        manager.update_sbc(sbc.id, status=Status.ONLINE)
        manager.log_status(sbc.id, Status.ONLINE, "Boot")

        result = manager.get_uptime(sbc.id)
        assert result is not None
        assert result["sbc_name"] == "uptime-sbc"
        assert result["current_status"] == "online"
        assert isinstance(result["current_uptime_seconds"], int)
        assert "current_uptime_formatted" in result
        assert "uptime_24h_percent" in result

    def test_get_uptime_offline(self, manager):
        """Test uptime for SBC that went offline."""
        sbc = manager.create_sbc(name="offline-sbc")
        manager.log_status(sbc.id, Status.ONLINE, "Boot")
        manager.log_status(sbc.id, Status.OFFLINE, "Shutdown")

        result = manager.get_uptime(sbc.id)
        assert result is not None
        assert result["current_uptime_seconds"] == 0

    def test_get_uptime_24h_percent(self, manager):
        """Test 24h uptime percentage is present and numeric."""
        sbc = manager.create_sbc(name="pct-sbc")
        manager.update_sbc(sbc.id, status=Status.ONLINE)
        manager.log_status(sbc.id, Status.ONLINE, "Boot")

        result = manager.get_uptime(sbc.id)
        assert result is not None
        assert isinstance(result["uptime_24h_percent"], float)

    def test_cleanup_old_status_logs(self, manager):
        """Test cleaning up old status log entries."""
        sbc = manager.create_sbc(name="cleanup-sbc")
        manager.log_status(sbc.id, Status.ONLINE)
        manager.log_status(sbc.id, Status.OFFLINE)

        # With large retention, nothing should be deleted
        deleted = manager.cleanup_old_status_logs(365)
        assert deleted == 0

        # All entries should still exist
        history = manager.get_status_history(sbc_id=sbc.id)
        assert len(history) == 2

    def test_cleanup_returns_int(self, manager):
        """Test cleanup returns integer count."""
        deleted = manager.cleanup_old_status_logs(30)
        assert isinstance(deleted, int)
        assert deleted >= 0


class TestStatusHistoryPruningKeepsUptime:
    """Pruning (health.status_retention_days) keeps what get_uptime reads:
    each board's newest row per status and the row in effect at the
    cutoff, so a board stable for longer than the retention keeps its
    uptime figures."""

    @staticmethod
    def _set_status(manager, sbc_id, status):
        """The current status alone; update_sbc would add a history row."""
        manager.db.execute_modify(
            "UPDATE sbcs SET status = ? WHERE id = ?", (status.value, sbc_id)
        )

    def _row(self, manager, sbc_id, status, days_ago, hours_ago=0):
        manager.db.execute_insert(
            "INSERT INTO status_log (sbc_id, status, logged_at) VALUES"
            " (?, ?, datetime('now', ?, ?))",
            (sbc_id, status, f"-{days_ago} days", f"-{hours_ago} hours"),
        )

    def _rows(self, manager, sbc_id):
        return [
            r["status"]
            for r in manager.db.execute(
                "SELECT status FROM status_log WHERE sbc_id = ?"
                " ORDER BY logged_at, id",
                (sbc_id,),
            )
        ]

    def test_board_stable_longer_than_retention(self, manager):
        sbc = manager.create_sbc(name="stable")
        self._set_status(manager, sbc.id, Status.ONLINE)
        self._row(manager, sbc.id, "offline", 101)
        self._row(manager, sbc.id, "online", 100)

        before = manager.get_uptime(sbc.id)
        assert manager.cleanup_old_status_logs(30) == 0
        after = manager.get_uptime(sbc.id)

        assert self._rows(manager, sbc.id) == ["offline", "online"]
        assert after["current_uptime_seconds"] >= 100 * 86400 - 5
        assert (
            abs(after["current_uptime_seconds"] - before["current_uptime_seconds"]) < 5
        )
        assert after["uptime_24h_percent"] == 100.0

    def test_flapping_history_pruned_but_uptime_unchanged(self, manager):
        sbc = manager.create_sbc(name="flappy")
        self._set_status(manager, sbc.id, Status.ONLINE)
        for days in range(60, 40, -1):  # old flapping, all past the cutoff
            self._row(manager, sbc.id, "offline", days, 12)
            self._row(manager, sbc.id, "online", days, 6)
        self._row(manager, sbc.id, "offline", 0, 10)  # within 24 h
        self._row(manager, sbc.id, "online", 0, 4)

        before = manager.get_uptime(sbc.id)
        deleted = manager.cleanup_old_status_logs(30)
        after = manager.get_uptime(sbc.id)

        assert deleted == 40 - 1  # all but the newest pre-cutoff row (online)
        assert self._rows(manager, sbc.id) == ["online", "offline", "online"]
        assert after["uptime_24h_percent"] == before["uptime_24h_percent"]
        assert 74 < after["uptime_24h_percent"] < 76  # down 6 h of 24
        assert (
            abs(after["current_uptime_seconds"] - before["current_uptime_seconds"]) < 5
        )

    def test_offline_board_keeps_its_last_online(self, manager):
        sbc = manager.create_sbc(name="dead")
        self._set_status(manager, sbc.id, Status.OFFLINE)
        self._row(manager, sbc.id, "online", 90)
        self._row(manager, sbc.id, "offline", 80)
        manager.cleanup_old_status_logs(30)
        assert self._rows(manager, sbc.id) == ["online", "offline"]
        result = manager.get_uptime(sbc.id)
        assert result["current_uptime_seconds"] == 0
        assert result["uptime_24h_percent"] == 0.0

    def test_nothing_due_skips_the_delete(self, manager):
        """Only the cheap state check runs when nothing is past the cutoff."""
        from unittest.mock import patch

        sbc = manager.create_sbc(name="fresh")
        self._row(manager, sbc.id, "online", 1)
        with patch.object(
            manager.db, "execute_modify", wraps=manager.db.execute_modify
        ) as modify:
            assert manager.cleanup_old_status_logs(30) == 0
        modify.assert_not_called()

    def test_second_prune_skipped_when_nothing_changed(self, manager):
        """The kept rows are past the cutoff, so "anything old?" stays true
        after the first prune; the DELETE still only runs again when a row
        could have become deletable."""
        from unittest.mock import patch

        sbc = manager.create_sbc(name="steady")
        self._row(manager, sbc.id, "offline", 90)
        self._row(manager, sbc.id, "online", 80, 5)
        self._row(manager, sbc.id, "online", 80)
        assert manager.cleanup_old_status_logs(30) == 1

        def delete_calls(run):
            with patch.object(
                manager.db, "execute_modify", wraps=manager.db.execute_modify
            ) as modify:
                deleted = run()
            return deleted, modify.call_count

        # Nothing new: skipped, though kept rows are past the cutoff.
        assert delete_calls(lambda: manager.cleanup_old_status_logs(30)) == (0, 0)
        # A new row may make a kept one deletable: the DELETE runs, and the
        # old offline row (no longer its status's newest, nor the row in
        # effect at the cutoff) goes.
        manager.log_status(sbc.id, Status.OFFLINE, "again")
        assert delete_calls(lambda: manager.cleanup_old_status_logs(30)) == (1, 1)
        # A different retention is a different question: it runs.
        assert delete_calls(lambda: manager.cleanup_old_status_logs(60))[1] == 1

    def test_cascade_delete_then_ageing_not_mistaken_for_no_change(self, manager):
        """A board's rows deleted (e.g. the board removed) plus a row ageing
        past the cutoff can leave the newest id and the count past the
        cutoff as they were; the total tells the states apart, so the prune
        that is now due still runs."""
        a = manager.create_sbc(name="a")
        b = manager.create_sbc(name="b")
        self._row(manager, a.id, "offline", 90)
        self._row(manager, a.id, "online", 80)
        self._row(manager, b.id, "online", 50)
        self._row(manager, a.id, "online", 1)  # newest id
        assert manager.cleanup_old_status_logs(30) == 0

        manager.db.execute_modify("DELETE FROM status_log WHERE sbc_id = ?", (b.id,))
        manager.db.execute_modify(
            "UPDATE status_log SET logged_at = datetime('now', '-40 days')"
            " WHERE id = (SELECT MAX(id) FROM status_log)"
        )
        # Newest id and the count past the cutoff are what they were ...
        retention, remembered = manager._prune_state
        now = manager._status_log_state("-30 days")
        assert now[:2] == remembered[:2] and now[2] != remembered[2]
        # ... and the online row 80 days old is deletable now.
        assert manager.cleanup_old_status_logs(30) == 1

    def test_remembered_state_includes_total(self, manager):
        sbc = manager.create_sbc(name="t")
        self._row(manager, sbc.id, "offline", 90)
        self._row(manager, sbc.id, "online", 80)
        manager.cleanup_old_status_logs(30)
        retention, (top, old, total) = manager._prune_state
        assert (retention, old, total) == (30, 2, 2)

    def test_batches_respect_limit_and_match_unbatched(self, manager, tmp_path):
        """Deleting in small batches ends where one big delete would."""
        from unittest.mock import patch

        from labctl.core.database import get_database
        from labctl.core.manager import ResourceManager

        def seed(m):
            ids = []
            for name in ("x", "y"):
                sbc = m.create_sbc(name=name)
                ids.append(sbc.id)
                for days in range(60, 31, -1):
                    for status, hours in (("offline", 12), ("online", 6)):
                        m.db.execute_insert(
                            "INSERT INTO status_log (sbc_id, status, logged_at)"
                            " VALUES (?, ?, datetime('now', ?, ?))",
                            (sbc.id, status, f"-{days} days", f"-{hours} hours"),
                        )
            return ids

        def remaining(m):
            return [
                (r["sbc_id"], r["status"])
                for r in m.db.execute(
                    "SELECT sbc_id, status FROM status_log"
                    " ORDER BY sbc_id, logged_at, id"
                )
            ]

        seed(manager)
        other = ResourceManager(get_database(tmp_path / "other.db"))
        seed(other)

        with patch.object(
            manager.db, "execute_modify", wraps=manager.db.execute_modify
        ) as modify:
            deleted = manager.cleanup_old_status_logs(30, batch_size=7)
        # 112 rows: 16 full batches of 7, then one that finds none.
        assert modify.call_count == 17
        for call in modify.call_args_list:
            assert call.args[1][-1] == 7  # every batch asked for at most 7
        one_shot = other.cleanup_old_status_logs(30, batch_size=100000)
        assert deleted == one_shot == 2 * (29 * 2 - 2)  # 2 kept per board
        assert remaining(manager) == remaining(other)

    def test_due_check_uses_index(self, manager):
        plan = " ".join(
            str(tuple(r))
            for r in manager.db.execute(
                "EXPLAIN QUERY PLAN SELECT EXISTS (SELECT 1 FROM status_log"
                " WHERE logged_at < datetime('now', '-30 days'))"
            )
        )
        assert "idx_status_log_logged_at" in plan

    def test_same_second_transitions_decided_by_id(self, manager):
        """CURRENT_TIMESTAMP has one-second resolution: an online and an
        offline row in the same second are ordered by id (logging order)."""
        up = manager.create_sbc(name="came-up")
        self._set_status(manager, up.id, Status.ONLINE)
        manager.db.execute_insert(
            "INSERT INTO status_log (sbc_id, status, logged_at)"
            " VALUES (?, 'offline', datetime('now', '-1 hours'))",
            (up.id,),
        )
        manager.db.execute_insert(
            "INSERT INTO status_log (sbc_id, status, logged_at)"
            " VALUES (?, 'online', datetime('now', '-1 hours'))",
            (up.id,),
        )
        assert manager.get_uptime(up.id)["current_uptime_seconds"] >= 3600 - 5

        down = manager.create_sbc(name="went-down")
        self._set_status(manager, down.id, Status.ONLINE)
        manager.db.execute_insert(
            "INSERT INTO status_log (sbc_id, status, logged_at)"
            " VALUES (?, 'online', datetime('now', '-1 hours'))",
            (down.id,),
        )
        manager.db.execute_insert(
            "INSERT INTO status_log (sbc_id, status, logged_at)"
            " VALUES (?, 'offline', datetime('now', '-1 hours'))",
            (down.id,),
        )
        assert manager.get_uptime(down.id)["current_uptime_seconds"] == 0

    def test_other_boards_unaffected(self, manager):
        a = manager.create_sbc(name="a")
        b = manager.create_sbc(name="b")
        self._row(manager, a.id, "online", 90)
        self._row(manager, a.id, "online", 80)
        self._row(manager, b.id, "online", 1)
        assert manager.cleanup_old_status_logs(30) == 1
        assert self._rows(manager, a.id) == ["online"]
        assert self._rows(manager, b.id) == ["online"]


class TestSBCToDict:
    """Tests for SBC.to_dict() serialization."""

    def test_to_dict_basic(self, manager):
        """Test basic SBC serialization without IDs."""
        sbc = manager.create_sbc(name="dict-sbc", project="proj", description="desc")
        d = sbc.to_dict()
        assert d["name"] == "dict-sbc"
        assert d["project"] == "proj"
        assert d["description"] == "desc"
        assert d["status"] == "unknown"
        assert "id" not in d

    def test_to_dict_with_ids(self, manager):
        """Test SBC serialization includes IDs when requested."""
        sbc = manager.create_sbc(name="id-sbc")
        d = sbc.to_dict(include_ids=True)
        assert "id" in d
        assert d["id"] == sbc.id

    def test_to_dict_with_serial_ports(self, manager):
        """Test serialization includes serial port data."""
        sbc = manager.create_sbc(name="port-sbc")
        manager.assign_serial_port(
            sbc.id,
            PortType.CONSOLE,
            "/dev/test",
            tcp_port=4000,
            alias="test-console",
        )
        sbc = manager.get_sbc_by_name("port-sbc")
        d = sbc.to_dict()
        assert "serial_ports" in d
        assert len(d["serial_ports"]) == 1
        assert d["serial_ports"][0]["type"] == "console"
        assert d["serial_ports"][0]["alias"] == "test-console"
        assert "id" not in d["serial_ports"][0]

    def test_to_dict_with_serial_ports_ids(self, manager):
        """Test port IDs included when include_ids=True."""
        sbc = manager.create_sbc(name="port-id-sbc")
        manager.assign_serial_port(sbc.id, PortType.CONSOLE, "/dev/test", tcp_port=4000)
        sbc = manager.get_sbc_by_name("port-id-sbc")
        d = sbc.to_dict(include_ids=True)
        assert "id" in d["serial_ports"][0]

    def test_to_dict_with_network(self, manager):
        """Test serialization includes network address data."""
        sbc = manager.create_sbc(name="net-sbc")
        manager.set_network_address(sbc.id, AddressType.ETHERNET, "192.168.1.100")
        sbc = manager.get_sbc_by_name("net-sbc")
        d = sbc.to_dict()
        assert "network_addresses" in d
        assert d["network_addresses"][0]["ip"] == "192.168.1.100"

    def test_to_dict_with_power_plug(self, manager):
        """Test serialization includes power plug data."""
        sbc = manager.create_sbc(name="power-sbc")
        manager.assign_power_plug(sbc.id, PlugType.TASMOTA, "192.168.1.50")
        sbc = manager.get_sbc_by_name("power-sbc")
        d = sbc.to_dict()
        assert "power_plug" in d
        assert d["power_plug"]["type"] == "tasmota"
        assert d["power_plug"]["address"] == "192.168.1.50"

    def test_to_dict_with_sdwire(self, manager):
        """Test serialization includes SDWire data."""
        sbc = manager.create_sbc(name="sdwire-sbc")
        device = manager.create_sdwire_device("sw1", "serial123")
        manager.assign_sdwire(sbc.id, device.id)
        sbc = manager.get_sbc_by_name("sdwire-sbc")
        d = sbc.to_dict()
        assert "sdwire" in d
        assert d["sdwire"]["name"] == "sw1"
        assert d["sdwire"]["serial_number"] == "serial123"

    def test_to_dict_empty_relations(self, manager):
        """Test serialization omits empty relation fields."""
        sbc = manager.create_sbc(name="empty-sbc")
        d = sbc.to_dict()
        assert "serial_ports" not in d
        assert "network_addresses" not in d
        assert "power_plug" not in d
        assert "sdwire" not in d


class TestUpsertBehavior:
    """Tests for atomic upsert (reassign) behavior."""

    def test_network_address_upsert(self, manager):
        """Test setting network address replaces existing."""
        sbc = manager.create_sbc(name="upsert-net")
        manager.set_network_address(sbc.id, AddressType.ETHERNET, "10.0.0.1")
        manager.set_network_address(sbc.id, AddressType.ETHERNET, "10.0.0.2")
        sbc = manager.get_sbc_by_name("upsert-net")
        eth_addrs = [
            a for a in sbc.network_addresses if a.address_type == AddressType.ETHERNET
        ]
        assert len(eth_addrs) == 1
        assert eth_addrs[0].ip_address == "10.0.0.2"

    def test_power_plug_upsert(self, manager):
        """Test assigning power plug replaces existing."""
        sbc = manager.create_sbc(name="upsert-power")
        manager.assign_power_plug(sbc.id, PlugType.TASMOTA, "192.168.1.50")
        manager.assign_power_plug(sbc.id, PlugType.SHELLY, "192.168.1.60")
        sbc = manager.get_sbc_by_name("upsert-power")
        assert sbc.power_plug is not None
        assert sbc.power_plug.plug_type == PlugType.SHELLY
        assert sbc.power_plug.address == "192.168.1.60"

    def test_sdwire_upsert(self, manager):
        """Test assigning SDWire replaces existing assignment."""
        sbc = manager.create_sbc(name="upsert-sdwire")
        dev1 = manager.create_sdwire_device("sw-a", "serial-a")
        dev2 = manager.create_sdwire_device("sw-b", "serial-b")
        manager.assign_sdwire(sbc.id, dev1.id)
        manager.assign_sdwire(sbc.id, dev2.id)
        sbc = manager.get_sbc_by_name("upsert-sdwire")
        assert sbc.sdwire is not None
        assert sbc.sdwire.name == "sw-b"


def _make_session(name: str = "agent-a", kind: str = "cli") -> tuple[str, str, str]:
    return (name, f"{kind}-{name}-session", kind)


class TestClaimAcquisition:
    """Acquisition, conflict, and basic ownership semantics."""

    def test_claim_sbc_success(self, manager):
        manager.create_sbc(name="sbc1")
        agent, sid, kind = _make_session()
        claim = manager.claim_sbc(
            sbc_name="sbc1",
            agent_name=agent,
            session_id=sid,
            session_kind=kind,
            duration_seconds=600,
            reason="bringup testing",
        )
        assert claim.id is not None
        assert claim.agent_name == agent
        assert claim.session_id == sid
        assert claim.is_active
        assert claim.duration_seconds == 600
        assert claim.expires_at is not None

    def test_claim_conflict_raises(self, manager):
        manager.create_sbc(name="sbc1")
        manager.claim_sbc(
            sbc_name="sbc1",
            agent_name="a",
            session_id="s1",
            session_kind="cli",
            duration_seconds=600,
            reason="first",
        )
        with pytest.raises(ClaimConflict) as excinfo:
            manager.claim_sbc(
                sbc_name="sbc1",
                agent_name="b",
                session_id="s2",
                session_kind="cli",
                duration_seconds=600,
                reason="second",
            )
        assert excinfo.value.claim.agent_name == "a"

    def test_claim_unknown_sbc_raises(self, manager):
        with pytest.raises(UnknownSBCError):
            manager.claim_sbc(
                sbc_name="missing",
                agent_name="a",
                session_id="s1",
                session_kind="cli",
                duration_seconds=60,
                reason="r",
            )

    def test_get_active_claim_returns_none_when_free(self, manager):
        manager.create_sbc(name="sbc1")
        assert manager.get_active_claim("sbc1") is None

    def test_context_json_roundtrip(self, manager):
        manager.create_sbc(name="sbc1")
        ctx = {"branch": "feat/claims", "ticket": "LAB-42"}
        claim = manager.claim_sbc(
            sbc_name="sbc1",
            agent_name="a",
            session_id="s1",
            session_kind="cli",
            duration_seconds=60,
            reason="r",
            context=ctx,
        )
        fetched = manager.get_active_claim("sbc1")
        assert claim.context == ctx
        assert fetched.context == ctx


class TestClaimRelease:
    """Explicit release, force-release, and session ownership enforcement."""

    def test_release_by_claimant(self, manager):
        manager.create_sbc(name="sbc1")
        manager.claim_sbc(
            sbc_name="sbc1",
            agent_name="a",
            session_id="s1",
            session_kind="cli",
            duration_seconds=60,
            reason="r",
        )
        released = manager.release_claim("sbc1", "s1")
        assert released.released_at is not None
        assert released.release_reason == ReleaseReason.RELEASED
        assert manager.get_active_claim("sbc1") is None

    def test_release_by_non_claimant_raises(self, manager):
        manager.create_sbc(name="sbc1")
        manager.claim_sbc(
            sbc_name="sbc1",
            agent_name="a",
            session_id="s1",
            session_kind="cli",
            duration_seconds=60,
            reason="r",
        )
        with pytest.raises(NotClaimantError):
            manager.release_claim("sbc1", "s2")

    def test_release_with_no_claim_raises(self, manager):
        manager.create_sbc(name="sbc1")
        with pytest.raises(ClaimNotFoundError):
            manager.release_claim("sbc1", "s1")

    def test_force_release_bypasses_session_check(self, manager):
        manager.create_sbc(name="sbc1")
        manager.claim_sbc(
            sbc_name="sbc1",
            agent_name="a",
            session_id="s1",
            session_kind="cli",
            duration_seconds=60,
            reason="r",
        )
        released = manager.force_release_claim(
            "sbc1", "stuck agent, need the bench", released_by="john"
        )
        assert released.released_at is not None
        assert released.release_reason == ReleaseReason.FORCE_RELEASED
        assert released.released_by == "john"
        assert manager.get_active_claim("sbc1") is None

    def test_allow_reclaim_after_release(self, manager):
        manager.create_sbc(name="sbc1")
        manager.claim_sbc(
            sbc_name="sbc1",
            agent_name="a",
            session_id="s1",
            session_kind="cli",
            duration_seconds=60,
            reason="r",
        )
        manager.release_claim("sbc1", "s1")
        # New claim by different session should succeed
        claim = manager.claim_sbc(
            sbc_name="sbc1",
            agent_name="b",
            session_id="s2",
            session_kind="cli",
            duration_seconds=60,
            reason="second",
        )
        assert claim.is_active


class TestClaimExpiryAndHeartbeat:
    """Expiry sweep, renewal, and heartbeat semantics."""

    def test_expire_stale_releases_past_deadline(self, manager, clock):
        manager.create_sbc(name="sbc1")
        # Claim with a 1-second duration; wait longer than grace
        manager.claim_sbc(
            sbc_name="sbc1",
            agent_name="a",
            session_id="s1",
            session_kind="cli",
            duration_seconds=1,
            reason="short",
        )
        clock.advance(1.2)
        # grace=0 lets the sweep release immediately past the deadline
        count = manager.expire_stale_claims(grace_seconds=0)
        assert count == 1
        history = manager.list_claim_history("sbc1")
        assert len(history) == 1
        assert history[0].release_reason == ReleaseReason.EXPIRED
        assert history[0].released_by == "system"

    def test_expired_claim_not_considered_active(self, manager, clock):
        manager.create_sbc(name="sbc1")
        manager.claim_sbc(
            sbc_name="sbc1",
            agent_name="a",
            session_id="s1",
            session_kind="cli",
            duration_seconds=1,
            reason="short",
        )
        clock.advance(1.2)
        # Even before a sweep runs, is_active (deadline-based) is False
        assert manager.get_active_claim("sbc1") is None

    def test_reclaim_over_expired_without_explicit_sweep(self, manager, clock):
        """Acquisition must succeed when the old claim is past its deadline,
        even if no sweep has run — claim_sbc sweeps inside the transaction."""
        manager.create_sbc(name="sbc1")
        manager.claim_sbc(
            sbc_name="sbc1",
            agent_name="a",
            session_id="s1",
            session_kind="cli",
            duration_seconds=1,
            reason="short",
        )
        clock.advance(1.2)
        # grace=0 so the in-transaction sweep fires
        claim = manager.claim_sbc(
            sbc_name="sbc1",
            agent_name="b",
            session_id="s2",
            session_kind="cli",
            duration_seconds=60,
            reason="takeover",
            grace_seconds=0,
        )
        assert claim.is_active
        assert claim.agent_name == "b"

    def test_renew_extends_deadline(self, manager, clock):
        manager.create_sbc(name="sbc1")
        original = manager.claim_sbc(
            sbc_name="sbc1",
            agent_name="a",
            session_id="s1",
            session_kind="cli",
            duration_seconds=60,
            reason="r",
        )
        clock.advance(1.05)
        renewed = manager.renew_claim("sbc1", "s1", duration_seconds=120)
        assert renewed.renewal_count == original.renewal_count + 1
        assert renewed.duration_seconds == 120
        assert renewed.expires_at > original.expires_at

    def test_renew_by_non_claimant_raises(self, manager):
        manager.create_sbc(name="sbc1")
        manager.claim_sbc(
            sbc_name="sbc1",
            agent_name="a",
            session_id="s1",
            session_kind="cli",
            duration_seconds=60,
            reason="r",
        )
        with pytest.raises(NotClaimantError):
            manager.renew_claim("sbc1", "s2")

    def test_heartbeat_advances_last_activity(self, manager, clock):
        manager.create_sbc(name="sbc1")
        original = manager.claim_sbc(
            sbc_name="sbc1",
            agent_name="a",
            session_id="s1",
            session_kind="cli",
            duration_seconds=60,
            reason="r",
        )
        clock.advance(1.05)
        assert manager.heartbeat_held_claim("sbc1", ClaimActor("s1")) is True
        fresh = manager.get_active_claim("sbc1")
        assert fresh.last_activity > original.last_activity
        assert fresh.expires_at > original.expires_at

    def test_heartbeat_from_other_session_silent_no_op(self, manager):
        manager.create_sbc(name="sbc1")
        manager.claim_sbc(
            sbc_name="sbc1",
            agent_name="a",
            session_id="s1",
            session_kind="cli",
            duration_seconds=60,
            reason="r",
        )
        assert (
            manager.heartbeat_held_claim("sbc1", ClaimActor("other-session")) is False
        )

    def test_heartbeat_with_no_claim_returns_false(self, manager):
        manager.create_sbc(name="sbc1")
        assert manager.heartbeat_held_claim("sbc1", ClaimActor("any")) is False

    def test_heartbeat_prevents_expiry(self, manager, clock):
        """A short-duration claim survives past its original deadline
        when heartbeats keep pushing the deadline forward."""
        manager.create_sbc(name="sbc1")
        manager.claim_sbc(
            sbc_name="sbc1",
            agent_name="a",
            session_id="s1",
            session_kind="cli",
            duration_seconds=2,
            reason="r",
        )
        # Heartbeat 3 times across 3 seconds — original 2s deadline
        # would have expired, but heartbeats push it forward.
        for _ in range(3):
            clock.advance(1.05)
            assert manager.heartbeat_held_claim("sbc1", ClaimActor("s1")) is True

        # Should still be active despite 3s elapsed on a 2s claim
        assert manager.get_active_claim("sbc1") is not None
        # ...and without heartbeats the 2s deadline still applies
        clock.advance(2.1)
        assert manager.get_active_claim("sbc1") is None
        assert manager.heartbeat_held_claim("sbc1", ClaimActor("s1")) is False


class TestClaimListing:
    """list_active_claims and list_claim_history."""

    def test_list_active_claims_across_sbcs(self, manager):
        manager.create_sbc(name="sbc1")
        manager.create_sbc(name="sbc2")
        manager.create_sbc(name="sbc3")
        manager.claim_sbc(
            sbc_name="sbc1",
            agent_name="a",
            session_id="s1",
            session_kind="cli",
            duration_seconds=60,
            reason="r",
        )
        manager.claim_sbc(
            sbc_name="sbc3",
            agent_name="c",
            session_id="s3",
            session_kind="mcp-stdio",
            duration_seconds=120,
            reason="r",
        )
        claims = manager.list_active_claims()
        names = {c.sbc_name for c in claims}
        assert names == {"sbc1", "sbc3"}

    def test_history_preserves_released_claims(self, manager):
        manager.create_sbc(name="sbc1")
        for i in range(3):
            manager.claim_sbc(
                sbc_name="sbc1",
                agent_name=f"a{i}",
                session_id=f"s{i}",
                session_kind="cli",
                duration_seconds=60,
                reason=f"cycle {i}",
            )
            manager.release_claim("sbc1", f"s{i}")
        history = manager.list_claim_history("sbc1")
        assert len(history) == 3
        # Newest first
        assert [c.agent_name for c in history] == ["a2", "a1", "a0"]


class TestClaimRequests:
    """Polite release request flow."""

    def test_record_request_and_surface_in_active_claim(self, manager):
        manager.create_sbc(name="sbc1")
        manager.claim_sbc(
            sbc_name="sbc1",
            agent_name="holder",
            session_id="s1",
            session_kind="cli",
            duration_seconds=60,
            reason="long run",
        )
        request = manager.record_release_request(
            "sbc1", requested_by="other-agent", reason="need the board"
        )
        assert request.id is not None
        claim = manager.get_active_claim("sbc1")
        assert len(claim.pending_requests) == 1
        assert claim.pending_requests[0].requested_by == "other-agent"

    def test_request_with_no_active_claim_raises(self, manager):
        manager.create_sbc(name="sbc1")
        with pytest.raises(ClaimNotFoundError):
            manager.record_release_request("sbc1", "me", "why not")


class TestDeleteSBCGatedByClaim:
    """Remove-SBC must refuse while a claim is active (spec gating matrix)."""

    def test_delete_sbc_refuses_while_claimed(self, manager):
        sbc = manager.create_sbc(name="sbc1")
        manager.claim_sbc(
            sbc_name="sbc1",
            agent_name="a",
            session_id="s1",
            session_kind="cli",
            duration_seconds=60,
            reason="r",
        )
        with pytest.raises(ClaimConflict):
            manager.delete_sbc(sbc.id)
        # SBC still exists
        assert manager.get_sbc(sbc.id) is not None

    def test_delete_sbc_force_succeeds_while_claimed(self, manager):
        sbc = manager.create_sbc(name="sbc1")
        manager.claim_sbc(
            sbc_name="sbc1",
            agent_name="a",
            session_id="s1",
            session_kind="cli",
            duration_seconds=60,
            reason="r",
        )
        assert manager.delete_sbc(sbc.id, force=True) is True
        assert manager.get_sbc(sbc.id) is None

    def test_delete_sbc_after_release_succeeds(self, manager):
        sbc = manager.create_sbc(name="sbc1")
        manager.claim_sbc(
            sbc_name="sbc1",
            agent_name="a",
            session_id="s1",
            session_kind="cli",
            duration_seconds=60,
            reason="r",
        )
        manager.release_claim("sbc1", "s1")
        assert manager.delete_sbc(sbc.id) is True


class TestDeadSessionRelease:
    """Session liveness check for mcp-stdio claims."""

    def test_dead_pid_releases_claim(self, manager, clock):
        """Claim by a dead PID gets released after grace expires."""
        from unittest.mock import patch

        manager.create_sbc(name="sbc1")
        manager.claim_sbc(
            sbc_name="sbc1",
            agent_name="dead-agent",
            session_id="mcp-stdio:99999-1700000000",
            session_kind="mcp-stdio",
            duration_seconds=1,
            reason="test",
        )
        clock.advance(1.2)

        with patch.object(type(manager), "_is_pid_alive", return_value=False):
            count = manager.release_dead_sessions(grace_seconds=0)

        assert count == 1
        history = manager.list_claim_history("sbc1")
        assert history[0].release_reason == ReleaseReason.SESSION_LOST

    def test_alive_pid_not_released(self, manager, clock):
        """Claim by a living PID is left alone."""
        from unittest.mock import patch

        manager.create_sbc(name="sbc1")
        manager.claim_sbc(
            sbc_name="sbc1",
            agent_name="live-agent",
            session_id="mcp-stdio:1-1700000000",
            session_kind="mcp-stdio",
            duration_seconds=1,
            reason="test",
        )
        clock.advance(1.2)

        # Same process: it started before the session epoch was recorded.
        with (
            patch.object(type(manager), "_is_pid_alive", return_value=True),
            patch.object(
                type(manager), "_process_start_epoch", return_value=1699999990.0
            ),
        ):
            count = manager.release_dead_sessions(grace_seconds=0)

        assert count == 0

    def test_cli_session_skipped(self, manager, clock):
        """CLI claims are not subject to PID liveness checks."""
        manager.create_sbc(name="sbc1")
        manager.claim_sbc(
            sbc_name="sbc1",
            agent_name="cli-user",
            session_id="cli-john@host",
            session_kind="cli",
            duration_seconds=1,
            reason="test",
        )
        clock.advance(1.2)
        count = manager.release_dead_sessions(grace_seconds=0)
        assert count == 0

    def test_grace_period_respected(self, manager):
        """Dead PID within grace period is not released."""
        from unittest.mock import patch

        manager.create_sbc(name="sbc1")
        manager.claim_sbc(
            sbc_name="sbc1",
            agent_name="dead-agent",
            session_id="mcp-stdio:99999-1700000000",
            session_kind="mcp-stdio",
            duration_seconds=600,
            reason="test",
        )
        # Claim still within its deadline — grace check won't trigger
        with patch.object(type(manager), "_is_pid_alive", return_value=False):
            count = manager.release_dead_sessions(grace_seconds=60)

        assert count == 0


class TestSessionLivenessPidRecycling:
    """Issue #3: a recycled PID must not count as the original MCP session."""

    EPOCH = 1700000000  # session epoch embedded in the session ID

    def _expired_claim(self, manager, clock, session_id):
        manager.create_sbc(name="sbc1")
        manager.claim_sbc(
            sbc_name="sbc1",
            agent_name="agent",
            session_id=session_id,
            session_kind="mcp-stdio",
            duration_seconds=1,
            reason="test",
        )
        clock.advance(1.2)

    def _release(self, manager, *, pid_alive, started):
        from unittest.mock import patch

        with (
            patch.object(type(manager), "_is_pid_alive", return_value=pid_alive),
            patch.object(type(manager), "_process_start_epoch", return_value=started),
        ):
            return manager.release_dead_sessions(grace_seconds=0)

    def test_recycled_pid_releases_as_session_lost(self, manager, clock):
        """PID alive but its process started after the session: not ours."""
        self._expired_claim(manager, clock, f"mcp-stdio:4242-{self.EPOCH}")

        count = self._release(manager, pid_alive=True, started=self.EPOCH + 3600.0)

        assert count == 1
        history = manager.list_claim_history("sbc1")
        assert history[0].release_reason == ReleaseReason.SESSION_LOST

    def test_original_process_kept(self, manager, clock):
        """PID alive and started before the epoch: the original session."""
        self._expired_claim(manager, clock, f"mcp-stdio:4242-{self.EPOCH}")

        assert self._release(manager, pid_alive=True, started=self.EPOCH - 5.0) == 0

    def test_start_within_slack_kept(self, manager, clock):
        """Rounding / small clock slew must not make a live session look dead."""
        self._expired_claim(manager, clock, f"mcp-stdio:4242-{self.EPOCH}")

        assert self._release(manager, pid_alive=True, started=self.EPOCH + 1.5) == 0

    def test_dead_pid_released_without_reading_start(self, manager, clock):
        self._expired_claim(manager, clock, f"mcp-stdio:4242-{self.EPOCH}")

        assert self._release(manager, pid_alive=False, started=None) == 1

    def test_unreadable_start_time_falls_back_to_pid_check(self, manager, clock):
        """Non-Linux or /proc unreadable: behave as before (PID only)."""
        self._expired_claim(manager, clock, f"mcp-stdio:4242-{self.EPOCH}")

        assert self._release(manager, pid_alive=True, started=None) == 0

    def test_recycled_pid_detected_for_user_session(self, manager, clock):
        """Authenticated MCP HTTP IDs end in ":<username>"; the epoch is
        still parsed, so a recycled PID is still caught."""
        self._expired_claim(manager, clock, f"mcp-stdio:4242-{self.EPOCH}:alice")

        assert self._release(manager, pid_alive=True, started=self.EPOCH + 3600.0) == 1

    def test_session_id_without_epoch_uses_pid_only(self, manager, clock):
        self._expired_claim(manager, clock, "mcp-stdio:4242")

        count = self._release(manager, pid_alive=True, started=self.EPOCH + 3600.0)

        assert count == 0

    @pytest.mark.skipif(
        not Path("/proc/self/stat").exists(), reason="needs Linux /proc"
    )
    def test_real_proc_start_time_of_this_process(self):
        """/proc parsing against a real process: this test runner."""
        import os

        from labctl.core.manager import ResourceManager

        started = ResourceManager._process_start_epoch(os.getpid())
        assert started is not None
        assert started <= time.time() + 1
        assert time.time() - started < 6 * 3600  # this test run began recently

    @pytest.mark.skipif(
        not Path("/proc/self/stat").exists(), reason="needs Linux /proc"
    )
    def test_real_recycled_pid_detected(self, manager, clock):
        """End to end with real /proc: our live PID + an epoch from before
        this process existed looks exactly like a recycled PID."""
        import os

        self._expired_claim(manager, clock, f"mcp-stdio:{os.getpid()}-{self.EPOCH}")

        assert manager.release_dead_sessions(grace_seconds=0) == 1

    def test_proc_stat_comm_with_spaces_and_parens(self):
        """comm is parenthesised and may itself contain ") " sequences."""
        from unittest.mock import mock_open, patch

        from labctl.core.manager import ResourceManager

        # Fields after comm: state(3) ... starttime is field 22.
        after_comm = ["S"] + ["0"] * 18 + ["500"] + ["0"] * 10
        stat = "77 (evil) name (x)) " + " ".join(after_comm) + "\n"
        files = {"/proc/77/stat": stat, "/proc/stat": "cpu 1 2\nbtime 1000\n"}

        def fake_open(path, *a, **k):
            return mock_open(read_data=files[path])()

        with (
            patch("builtins.open", side_effect=fake_open),
            patch("os.sysconf", return_value=100),
        ):
            assert ResourceManager._process_start_epoch(77) == 1000 + 500 / 100

    def test_missing_proc_returns_none(self):
        from labctl.core.manager import ResourceManager

        assert ResourceManager._process_start_epoch(2**31 - 1) is None


class TestPruneReleasedClaims:
    """Auto-prune of old released claims."""

    def test_prune_removes_old_released(self, manager):
        manager.create_sbc(name="sbc1")
        manager.claim_sbc(
            sbc_name="sbc1",
            agent_name="a",
            session_id="s1",
            session_kind="cli",
            duration_seconds=60,
            reason="r",
        )
        manager.release_claim("sbc1", "s1")
        # Backdate released_at to 60 days ago
        manager.db.execute_modify(
            "UPDATE claims SET released_at = datetime('now', '-60 days')"
        )
        count = manager.prune_released_claims(older_than_days=30)
        assert count == 1

    def test_prune_keeps_recent_released(self, manager):
        manager.create_sbc(name="sbc1")
        manager.claim_sbc(
            sbc_name="sbc1",
            agent_name="a",
            session_id="s1",
            session_kind="cli",
            duration_seconds=60,
            reason="r",
        )
        manager.release_claim("sbc1", "s1")
        count = manager.prune_released_claims(older_than_days=30)
        assert count == 0

    def test_prune_never_touches_active(self, manager):
        manager.create_sbc(name="sbc1")
        manager.claim_sbc(
            sbc_name="sbc1",
            agent_name="a",
            session_id="s1",
            session_kind="cli",
            duration_seconds=600,
            reason="r",
        )
        count = manager.prune_released_claims(older_than_days=0)
        assert count == 0


class TestClaimMetrics:
    """get_claim_metrics aggregate stats."""

    def test_empty_metrics(self, manager):
        m = manager.get_claim_metrics()
        assert m["total"] == 0
        assert m["active"] == 0
        assert m["avg_duration_seconds"] is None

    def test_metrics_after_claim_release_cycle(self, manager):
        manager.create_sbc(name="sbc1")
        manager.claim_sbc(
            sbc_name="sbc1",
            agent_name="a",
            session_id="s1",
            session_kind="cli",
            duration_seconds=60,
            reason="r",
        )
        m = manager.get_claim_metrics()
        assert m["total"] == 1
        assert m["active"] == 1

        manager.release_claim("sbc1", "s1")
        m = manager.get_claim_metrics()
        assert m["total"] == 1
        assert m["active"] == 0
        assert m["released"] == 1
        assert m["avg_duration_seconds"] is not None


class TestSbcsUsingSerialLinks:
    """Boards whose ports reach their adapter through /dev/lab links (#41)."""

    @pytest.fixture
    def boards(self, manager):
        dev = manager.create_serial_device("port-a", "1-1.1")
        manager.create_serial_device("port-b", "1-1.2")
        a = manager.create_sbc(name="by-link")
        b = manager.create_sbc(name="by-registration")
        c = manager.create_sbc(name="by-node")
        d = manager.create_sbc(name="legacy")
        manager.assign_serial_port(a.id, PortType.CONSOLE, "/dev/lab/port-b", 4001)
        manager.assign_serial_port(
            b.id, PortType.CONSOLE, "/dev/lab/port-a", 4002, serial_device_id=dev.id
        )
        manager.assign_serial_port(c.id, PortType.CONSOLE, "/dev/ttyUSB3", 4003)
        manager.db.execute_modify(
            "INSERT INTO serial_ports (sbc_id, port_type, device_path, tcp_port,"
            " baud_rate) VALUES (?, 'debug', 'port-c', 4004, 115200)",
            (d.id,),
        )
        return manager

    def test_by_name(self, boards):
        assert boards.sbcs_using_serial_links({"port-a"}) == ["by-registration"]
        assert boards.sbcs_using_serial_links({"port-b"}) == ["by-link"]
        assert boards.sbcs_using_serial_links({"port-c"}) == ["legacy"]

    def test_none_means_any_link(self, boards):
        assert boards.sbcs_using_serial_links(None) == [
            "by-link",
            "by-registration",
            "legacy",
        ]

    def test_empty_and_unused(self, boards):
        assert boards.sbcs_using_serial_links(set()) == []
        assert boards.sbcs_using_serial_links({"nope"}) == []


class TestLabLinkName:
    """A port path is normalised before the /dev/lab/ test (#41 review)."""

    @pytest.mark.parametrize(
        "path, name",
        [
            ("/dev/lab/port-a", "port-a"),
            ("/dev//lab/./port-a", "port-a"),
            ("//dev/lab/port-a", "port-a"),
            ("/dev/lab/../lab/port-a", "port-a"),
            ("/dev/serial/../lab/port-a", "port-a"),
            ("port-a", "port-a"),
            ("/dev/lab/sub/port-a", None),
            ("/dev/lab/", None),
            ("/dev/ttyUSB0", None),
            ("dev/lab/port-a", None),
            (None, None),
        ],
    )
    def test_lab_link_name(self, manager, path, name):
        assert manager._lab_link_name(path) == name

    def test_unnormalised_path_found(self, manager):
        manager.create_serial_device("port-a", "1-1.1")
        sbc = manager.create_sbc(name="odd-path")
        manager.db.execute_modify(
            "INSERT INTO serial_ports (sbc_id, port_type, device_path, tcp_port,"
            " baud_rate) VALUES (?, 'console', '/dev//lab/./port-a', 4010, 115200)",
            (sbc.id,),
        )
        assert manager.sbcs_using_serial_links({"port-a"}) == ["odd-path"]


class TestOutletRule:
    """One outlet-sharing rule for the manager and the REST/web guard
    (#41 review 3)."""

    def test_outlet_key_normalises_address(self):
        from labctl.core.manager import outlet_key

        assert outlet_key(PlugType.TASMOTA, " 10.0.0.5 ", 2) == outlet_key(
            "tasmota", "10.0.0.5", 2
        )
        assert outlet_key("kasa", "Plug.Local", None) == ("kasa", "plug.local", 1)

    @pytest.mark.parametrize(
        "a, b, overlap",
        [
            (("tasmota", "h", 1), ("tasmota", "h", 1), True),
            (("tasmota", "h", 1), ("tasmota", "h", 2), False),
            (("tasmota", "h", 0), ("tasmota", "h", 2), True),
            (("tasmota", "h", 2), ("tasmota", "h", 0), True),
            (("tasmota", "h", 1), ("tasmota", "g", 1), False),
            (("tasmota", "h", 1), ("shelly", "h", 1), False),
        ],
    )
    def test_outlets_overlap(self, a, b, overlap):
        from labctl.core.manager import outlets_overlap

        assert outlets_overlap(a, b) is overlap

    def test_sharing_hardware_uses_the_rule(self, manager):
        a = manager.create_sbc(name="a")
        b = manager.create_sbc(name="b")
        c = manager.create_sbc(name="c")
        whole = manager.create_sbc(name="whole")
        manager.assign_power_plug(a.id, PlugType.TASMOTA, "10.0.0.5", 1)
        manager.assign_power_plug(b.id, PlugType.TASMOTA, " 10.0.0.5", 1)
        manager.assign_power_plug(c.id, PlugType.TASMOTA, "10.0.0.5", 2)
        manager.db.execute_modify(
            "INSERT INTO power_plugs (sbc_id, plug_type, address, plug_index)"
            " VALUES (?, 'tasmota', '10.0.0.5', 0)",
            (whole.id,),
        )
        assert manager.sbcs_sharing_hardware(plug=("tasmota", "10.0.0.5", 1)) == [
            "a",
            "b",
            "whole",
        ]


class TestOneLinkParser:
    """_lab_link_name and _resolve_serial_device_id parse paths the same
    way (#41 review 5)."""

    @pytest.mark.parametrize(
        "path",
        ["/dev/lab/port-x", "/dev//lab/port-x", "//dev/lab/./port-x", "port-x"],
    )
    def test_same_device_for_every_spelling(self, manager, path):
        device = manager.create_serial_device("port-x", "1-1.1")
        assert manager._lab_link_name(path) == "port-x"
        assert manager._resolve_serial_device_id(path) == device.id

    @pytest.mark.parametrize("path", ["/dev/ttyUSB0", "/dev/lab/sub/port-x", ""])
    def test_other_paths_resolve_to_nothing(self, manager, path):
        manager.create_serial_device("port-x", "1-1.1")
        assert manager._resolve_serial_device_id(path) is None

    def test_plug_prefilter_matches_case_and_spaces(self, manager):
        a = manager.create_sbc(name="a")
        b = manager.create_sbc(name="b")
        manager.assign_power_plug(a.id, PlugType.TASMOTA, "Plug-1.Local", 1)
        manager.assign_power_plug(b.id, PlugType.KASA, "plug-1.local", 1)
        assert manager.sbcs_sharing_hardware(plug=("tasmota", " plug-1.local ", 1)) == [
            "a"
        ]

    def test_plug_address_with_tab_or_newline_still_shares(self, manager):
        """Addresses are compared as outlet_key does (str.strip), which SQLite
        trim() alone would not match."""
        a = manager.create_sbc(name="a")
        b = manager.create_sbc(name="b")
        manager.assign_power_plug(a.id, PlugType.TASMOTA, "pdu1\n", 1)
        manager.assign_power_plug(b.id, PlugType.TASMOTA, "\tPDU1", 1)
        assert manager.sbcs_sharing_hardware(plug=("tasmota", "pdu1", 1)) == [
            "a",
            "b",
        ]


class TestEndSessionClaims:
    """ResourceManager.end_session_claims: an exiting MCP server's open
    claims end as session-lost, with no release statement."""

    def test_numeric_prefix_is_not_the_session(self, tmp_path):
        """mcp-http:12-3 ends its own claims and its users' (12-3:alice),
        not mcp-http:12-34's."""
        manager = get_manager(tmp_path / "lab.db")
        for name in ("a", "b", "c"):
            manager.create_sbc(name=name)
        self._claim(manager, "mcp-http:12-3", "a", "mcp-http")
        self._claim(manager, "mcp-http:12-34", "b", "mcp-http")
        self._claim(manager, "mcp-http:12-3:alice", "c", "mcp-http", "alice")
        ended = manager.end_session_claims("mcp-http:12-3")
        assert sorted(c.sbc_name for c in ended) == ["a", "c"]
        assert manager.get_active_claim("b") is not None

    @staticmethod
    def _claim(manager, session, sbc="pi", kind="mcp-stdio", owner=None):
        return manager.claim_sbc(
            sbc_name=sbc,
            agent_name="t",
            session_id=session,
            session_kind=kind,
            duration_seconds=600,
            reason="r",
            owner=owner,
        )

    @staticmethod
    def _past_deadline(manager, claim, seconds):
        from datetime import timedelta

        from labctl.core import timeutil

        manager.db.execute_modify(
            "UPDATE claims SET expires_at = ? WHERE id = ?",
            (
                manager._fmt_ts(timeutil.now() - timedelta(seconds=seconds)),
                claim.id,
            ),
        )

    def test_returns_the_ended_claims_as_stored(self, manager):
        from labctl.core.models import Claim

        manager.create_sbc(name="pi")
        claim = self._claim(manager, "mcp-stdio:1-1")
        [ended] = manager.end_session_claims("mcp-stdio:1-1")
        assert isinstance(ended, Claim)
        assert ended.id == claim.id
        assert ended.sbc_name == "pi"
        assert ended.release_reason == ReleaseReason.SESSION_LOST
        assert ended.released_by == "system"
        assert ended.released_at is not None
        assert not ended.has_statement
        assert ended.statement_dict() is None
        assert manager.get_open_claim("pi") is None
        rows = manager.db.execute(
            "SELECT action, entity_name FROM audit_log"
            " WHERE action IN ('release', 'session_lost')"
        )
        assert [(r["action"], r["entity_name"]) for r in rows] == [
            ("session_lost", "pi")
        ]

    def test_nothing_open_returns_empty(self, manager):
        manager.create_sbc(name="pi")
        assert manager.end_session_claims("mcp-stdio:1-1") == []

    def test_per_user_sessions_included(self, manager):
        manager.create_sbc(name="pi")
        manager.create_sbc(name="pj")
        self._claim(manager, "mcp-http:1-1:alice", kind="mcp-http", owner="alice")
        self._claim(manager, "mcp-http:1-1:bob", "pj", kind="mcp-http", owner="bob")
        ended = manager.end_session_claims("mcp-http:1-1")
        assert sorted(c.sbc_name for c in ended) == ["pi", "pj"]
        assert {c.release_reason for c in ended} == {ReleaseReason.SESSION_LOST}

    def test_other_sessions_sharing_a_prefix_untouched(self, manager):
        manager.create_sbc(name="pi")
        manager.create_sbc(name="pj")
        manager.create_sbc(name="pk")
        self._claim(manager, "mcp-stdio:1-10", "pi")  # another epoch
        self._claim(manager, "mcp-http:1-1x:alice", "pj", kind="mcp-http")
        self._claim(manager, "mcp-stdio:1-1", "pk")
        ended = manager.end_session_claims("mcp-stdio:1-1")
        assert [c.sbc_name for c in ended] == ["pk"]
        assert manager.end_session_claims("mcp-http:1-1") == []
        assert manager.get_active_claim("pi") is not None
        assert manager.get_active_claim("pj") is not None

    def test_like_wildcards_are_literal(self, manager):
        manager.create_sbc(name="pi")
        manager.create_sbc(name="pj")
        self._claim(manager, "mcp-http:1-1x:alice", kind="mcp-http", owner="alice")
        assert manager.end_session_claims("mcp-http:1-1_") == []
        assert manager.end_session_claims("mcp-http:1-1%") == []
        assert manager.end_session_claims("mcp-http:%") == []
        assert manager.get_active_claim("pi") is not None
        # A session ID that really has them is matched as written.
        self._claim(manager, "mcp-stdio:a_b%c", "pj")
        assert manager.end_session_claims("mcp-stdio:a_b%c")[0].sbc_name == "pj"
        assert manager.get_active_claim("pi") is not None

    def test_claim_past_its_deadline_is_left_to_the_sweep(self, manager):
        """Even inside the grace period: it expired, and is recorded so."""
        manager.create_sbc(name="pi")
        claim = self._claim(manager, "mcp-stdio:5-5")
        self._past_deadline(manager, claim, 5)
        assert manager.end_session_claims("mcp-stdio:5-5") == []
        assert manager.expire_stale_claims(grace_seconds=60) == 0
        assert manager.expire_stale_claims(grace_seconds=0) == 1
        [ended] = manager.list_claim_history("pi")
        assert ended.release_reason == ReleaseReason.EXPIRED

    def test_race_with_release_claim_one_outcome(self, manager):
        """The holder's release and the exit's end race: exactly one wins,
        and exactly one event records it."""
        import threading

        from labctl.core.models import ReleaseStatement

        manager.create_sbc(name="pi")
        rounds = 15
        for _ in range(rounds):
            self._claim(manager, "mcp-stdio:5-5")
            results = {}
            barrier = threading.Barrier(2)

            def release():
                barrier.wait()
                try:
                    manager.release_claim(
                        "pi",
                        "mcp-stdio:5-5",
                        statement=ReleaseStatement(summary="s", functional="yes"),
                    )
                    results["release"] = True
                except ClaimNotFoundError:
                    results["release"] = False

            def end():
                barrier.wait()
                results["end"] = manager.end_session_claims("mcp-stdio:5-5")

            threads = [threading.Thread(target=release), threading.Thread(target=end)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=30)
            assert manager.get_open_claim("pi") is None
            last = manager.list_claim_history("pi")[0]
            if results["release"]:
                assert results["end"] == []
                assert last.release_reason == ReleaseReason.RELEASED
                assert last.has_statement
            else:
                assert [c.id for c in results["end"]] == [last.id]
                assert last.release_reason == ReleaseReason.SESSION_LOST
        rows = manager.db.execute(
            "SELECT COUNT(*) AS n FROM audit_log"
            " WHERE action IN ('release', 'session_lost')"
        )
        assert rows[0]["n"] == rounds

    def test_race_with_expiry_sweep_disjoint(self, manager):
        import threading

        manager.create_sbc(name="pi")
        manager.create_sbc(name="pj")
        self._claim(manager, "mcp-stdio:5-5", "pi")
        stale = self._claim(manager, "mcp-stdio:5-5", "pj")
        self._past_deadline(manager, stale, 600)
        barrier = threading.Barrier(2)
        out = {}

        def sweep():
            barrier.wait()
            out["sweep"] = manager.expire_stale_claims(grace_seconds=0)

        def end():
            barrier.wait()
            out["end"] = manager.end_session_claims("mcp-stdio:5-5")

        threads = [threading.Thread(target=sweep), threading.Thread(target=end)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        assert out["sweep"] == 1
        assert [c.sbc_name for c in out["end"]] == ["pi"]
        [pj] = manager.list_claim_history("pj")
        assert pj.release_reason == ReleaseReason.EXPIRED
        [pi] = manager.list_claim_history("pi")
        assert pi.release_reason == ReleaseReason.SESSION_LOST


def _audit_context(actor):
    from labctl.core import audit

    return audit.activity_context(actor, "cli")


class TestCustodyActivityQuery:
    """ResourceManager._custody_activity names no index: the planner picks
    the audit_log indexes on its own, and a database missing them still
    answers."""

    @staticmethod
    def _populate(manager, path, rows=20_000):
        import sqlite3
        from datetime import timedelta

        from labctl.core import timeutil

        target = manager.create_sbc(name="target")
        for i in range(20):
            manager.create_sbc(name=f"b{i:02d}")
        now = timeutil.now()
        data = []
        for i in range(rows):
            offset = i % 20
            data.append(
                (
                    "power_cycle",
                    "sbc",
                    target.id + 1 + offset,
                    f"b{offset:02d}",
                    timeutil.to_db_ms(now - timedelta(seconds=i * 6)),
                    "cli:x",
                    "cli",
                    "ok",
                )
            )
        for i in range(rows // 4):
            data.append(
                (
                    "pre_power_apply",
                    "binding",
                    7,
                    f"target:strap{i % 3}",
                    timeutil.to_db_ms(now - timedelta(seconds=i * 3)),
                    "daemon",
                    "daemon",
                    "ok",
                )
            )
        conn = sqlite3.connect(path)
        conn.executemany(
            "INSERT INTO audit_log (action, entity_type, entity_id, entity_name,"
            " logged_at, actor, source, result) VALUES (?,?,?,?,?,?,?,?)",
            data,
        )
        conn.commit()
        conn.close()
        manager.claim_sbc(
            "target", "me", "s-me", "mcp-stdio", 600, "r", custody_id="me"
        )
        manager.release_claim("target", "s-me")

    @staticmethod
    def _custody_sql(manager, custody_id):
        from unittest.mock import patch

        captured = []
        real = manager.db.execute

        def spy(sql, params=()):
            if "binding_ranges" in sql:
                captured.append((sql, params))
            return real(sql, params)

        with patch.object(manager.db, "execute", side_effect=spy):
            manager.get_custody("target", custody_id, full=True)
        [(sql, params)] = captured
        return sql, params

    @pytest.mark.parametrize("analyze", [False, True], ids=["no-stats", "analyzed"])
    @pytest.mark.parametrize("custody_id", ["me", "stranger"])
    def test_plan_uses_the_indexes(self, tmp_path, analyze, custody_id):
        import sqlite3

        path = tmp_path / "big.db"
        manager = get_manager(path)
        self._populate(manager, path)
        sql, params = self._custody_sql(manager, custody_id)
        assert "INDEXED BY" not in sql
        conn = sqlite3.connect(path)
        if analyze:
            conn.execute("ANALYZE")
        plan = [row[-1] for row in conn.execute("EXPLAIN QUERY PLAN " + sql, params)]
        conn.close()
        about_log = [d for d in plan if "audit_log" in d]
        assert about_log and not any(d.startswith("SCAN audit_log") for d in plan)
        assert any("idx_audit_log_entity_time" in d for d in about_log), plan
        assert any("idx_audit_log_entity_name_time" in d for d in about_log), plan

    def test_answers_without_the_indexes(self, tmp_path):
        """A database whose custody indexes are gone (dropped, or a copy
        made without them): the same answer, read the slow way."""
        import sqlite3

        path = tmp_path / "big.db"
        manager = get_manager(path)
        self._populate(manager, path, rows=2_000)
        with _audit_context("cli:bob"):
            manager.update_sbc(manager.get_sbc_by_name("target").id, description="x")
        before = manager.get_custody("target", "me", full=True)
        assert before["actions_since"] == [
            {"actor": "cli:bob", "counts": {"update_sbc": 1}}
        ]
        conn = sqlite3.connect(path)
        conn.execute("DROP INDEX idx_audit_log_entity_time")
        conn.execute("DROP INDEX idx_audit_log_entity_name_time")
        conn.commit()
        conn.close()
        assert manager.get_custody("target", "me", full=True) == before
