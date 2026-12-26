"""
Resource manager for lab controller.

Provides CRUD operations for SBCs, serial ports, network addresses, and power plugs.
"""

import json
import logging
import math
import os
import sqlite3
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterable, Optional, Sequence, Union

from labctl.core import audit, timeutil
from labctl.core.audit import ACTIVITY_RETENTION_DAYS
from labctl.core.custody import (
    CUSTODY_ACTIONS,
    CUSTODY_COMPACT_MAX_HOLDERS,
    FULL_CAPS,
    BoardMap,
    Row,
    claim_end,
    counted_rows,
    custody_block,
    custody_horizon,
    parse_since,
    row_sbc_id,
    select_claims,
    warning_text,
)
from labctl.core.database import DEFAULT_TIMEOUT_SECONDS as DEFAULT_DB_TIMEOUT
from labctl.core.database import Database, get_database
from labctl.core.models import (
    CHANGES_MAX_PER_CLAIM,
    POST_POWER_REFUSED,
    SBC,
    Actuator,
    ActuatorChannel,
    ActuatorKind,
    AddressType,
    Binding,
    ChangeDeclaration,
    ChannelState,
    Claim,
    ClaimActor,
    ClaimConflict,
    ClaimHold,
    ClaimNotFoundError,
    ClaimRequest,
    ClaimRequiredError,
    CustodyChange,
    CustodyStatus,
    DesiredState,
    DriverName,
    Functional,
    NetworkAddress,
    NonfunctionalRelease,
    NonfunctionalUnacknowledgedError,
    NotClaimantError,
    NotOperatorError,
    PlugType,
    PortType,
    PowerPlug,
    ReleaseReason,
    ReleaseStatement,
    SamplePhase,
    SDWireDevice,
    SerialDevice,
    SerialPort,
    SessionKind,
    ShapeMode,
    Status,
    TooManyChangesError,
    UnknownSBCError,
    check_claim_text,
    custody_key,
    derived_custody_id,
    fingerprint_json,
    json_object,
    normalize_custody_key,
    validate_custody_id,
)

logger = logging.getLogger(__name__)

#: How long a lapsed claim is news to its holder (#73): tool-result notices
#: and require_claim refusals name lapses no older than this. Over HTTP a
#: user's claims from earlier sessions count as theirs, and a weeks-old
#: lapse would read as one that just happened.
LAPSE_NOTICE_SECONDS = 24 * 3600


def _norm_usb_id(value: str) -> str:
    """``1A86``, ``0x1a86`` and ``0x01a86`` name the same USB VID/PID."""
    value = value.strip()
    try:
        return format(int(value, 16), "04x")
    except ValueError:
        return value.lower()


def outlet_key(plug_type, address: str, plug_index: int) -> tuple:
    """A plug outlet as the sharing rule compares it: type, address text
    (trimmed, case-folded) and outlet index. Two different addresses for
    one plug (a hostname and its IP) are not recognised as the same."""
    plug_type = getattr(plug_type, "value", plug_type)
    index = plug_index if plug_index is not None else 1
    return (plug_type, (address or "").strip().lower(), index)


def outlets_overlap(a: tuple, b: tuple) -> bool:
    """Whether switching outlet ``a`` switches outlet ``b`` (keys from
    :func:`outlet_key`). An index below 1 (rows saved before assignment
    refused it) addresses the whole device on Tasmota (Power0), so it
    overlaps every outlet on that address."""
    return a[:2] == b[:2] and (a[2] == b[2] or a[2] < 1 or b[2] < 1)


def plug_outlet_key(plug) -> tuple:
    """:func:`outlet_key` of a PowerPlug."""
    return outlet_key(plug.plug_type, plug.address, plug.plug_index)


# What a recorded action leaves the board's power at (observed state).
_POWER_AFTER = {
    "power_on": "on",
    "power_cycle": "on",
    # The recovery composites end by powering the board on.
    "enter_recovery": "on",
    "exit_recovery": "on",
    "power_off": "off",
}
# Where an action leaves the SD card: flashing and file updates need the
# card on the host (the front ends switch it there first, recorded) and
# don't switch it themselves (sdwire.controller).
_SDWIRE_AFTER = {
    "sdwire_to_host": "host",
    "sdwire_to_dut": "dut",
    "flash_image": "host",
    "sdwire_update": "host",
}
_SDWIRE_SWITCHES = ("sdwire_to_host", "sdwire_to_dut")


#: The earliest time a datetime holds, as aware UTC (a ``since`` of year 1).
_EARLIEST = datetime.min.replace(tzinfo=timeutil.UTC)

#: The most claim keys (session ids and owners) the compact block names in
#: SQL to load only the claims that can attribute its rows; past this it
#: builds every claim in the window (SQLite caps bound parameters).
_MAX_NAMED_KEYS = 500


def _row_holder_keys(rows: Iterable[Row]) -> tuple[frozenset[str], frozenset[str]]:
    """The session ids and owners the counted rows' actors hold claims by
    (ClaimActor.keys): only claims of those can attribute a row."""
    sessions: set[str] = set()
    owners: set[str] = set()
    for actor in {row.actor for row in rows if row.actor}:
        for kind, value in ClaimActor.for_activity(actor).keys():
            (sessions if kind == "session" else owners).add(value)
    return frozenset(sessions), frozenset(owners)


class ResourceManager:
    """Manager for lab resources (SBCs, ports, etc.)."""

    def __init__(self, db: Database, *, base_tcp_port: int = 4000):
        """
        Initialize resource manager.

        Args:
            db: Initialized database instance
            base_tcp_port: Lowest TCP port auto-assignment gives a serial
                port (``serial.base_tcp_port``)
        """
        self.db = db
        self.base_tcp_port = base_tcp_port
        # cleanup_old_status_logs: what status_log looked like after the
        # last prune, so an hourly call with nothing new to prune is cheap.
        self._prune_state: Optional[tuple] = None

    # --- SBC Operations ---

    def create_sbc(
        self,
        name: str,
        project: Optional[str] = None,
        description: Optional[str] = None,
        ssh_user: str = "root",
    ) -> SBC:
        """
        Create a new SBC record.

        Args:
            name: Unique name for the SBC
            project: Optional project name
            description: Optional description
            ssh_user: SSH username (default: root)

        Returns:
            Created SBC instance

        Raises:
            ValueError: If name already exists
        """
        # Check for duplicate name
        existing = self.get_sbc_by_name(name)
        if existing:
            raise ValueError(f"SBC with name '{name}' already exists")

        sbc_id = self.db.execute_insert(
            """
            INSERT INTO sbcs (name, project, description, ssh_user)
            VALUES (?, ?, ?, ?)
            """,
            (name, project, description, ssh_user),
        )

        self._audit_log("create", "sbc", sbc_id, name, f"Created SBC: {name}")

        return self.get_sbc(sbc_id)

    def get_sbc(self, sbc_id: int) -> Optional[SBC]:
        """Get SBC by ID with all related objects."""
        row = self.db.execute_one("SELECT * FROM sbcs WHERE id = ?", (sbc_id,))
        if not row:
            return None

        sbc = SBC.from_row(row)
        self._load_sbc_relations(sbc)
        return sbc

    def get_sbc_by_name(self, name: str) -> Optional[SBC]:
        """Get SBC by name with all related objects."""
        row = self.db.execute_one("SELECT * FROM sbcs WHERE name = ?", (name,))
        if not row:
            return None

        sbc = SBC.from_row(row)
        self._load_sbc_relations(sbc)
        return sbc

    def _load_serial_device(self, port: SerialPort) -> None:
        """Load the serial device for a port if it has one."""
        if port.serial_device_id:
            dev_row = self.db.execute_one(
                "SELECT * FROM serial_devices WHERE id = ?",
                (port.serial_device_id,),
            )
            if dev_row:
                port.serial_device = SerialDevice.from_row(dev_row)

    def _load_sbc_relations(self, sbc: SBC) -> None:
        """Load related objects for an SBC."""
        # Load serial ports
        rows = self.db.execute("SELECT * FROM serial_ports WHERE sbc_id = ?", (sbc.id,))
        sbc.serial_ports = [SerialPort.from_row(r) for r in rows]
        for port in sbc.serial_ports:
            self._load_serial_device(port)

        # Load network addresses
        rows = self.db.execute(
            "SELECT * FROM network_addresses WHERE sbc_id = ?", (sbc.id,)
        )
        sbc.network_addresses = [NetworkAddress.from_row(r) for r in rows]

        # Load power plug
        row = self.db.execute_one(
            "SELECT * FROM power_plugs WHERE sbc_id = ?", (sbc.id,)
        )
        if row:
            sbc.power_plug = PowerPlug.from_row(row)

        # Load SDWire assignment
        row = self.db.execute_one(
            """SELECT sd.* FROM sdwire_devices sd
               JOIN sdwire_assignments sa ON sa.sdwire_device_id = sd.id
               WHERE sa.sbc_id = ?""",
            (sbc.id,),
        )
        if row:
            sbc.sdwire = SDWireDevice.from_row(row)

    def _load_sbc_relations_batch(self, sbcs: list[SBC]) -> None:
        """Load related objects for many SBCs using batched queries."""
        if not sbcs:
            return

        sbc_by_id = {sbc.id: sbc for sbc in sbcs if sbc.id is not None}
        if not sbc_by_id:
            return

        for sbc in sbcs:
            sbc.serial_ports = []
            sbc.network_addresses = []
            sbc.power_plug = None
            sbc.sdwire = None

        placeholders = ",".join("?" for _ in sbc_by_id)
        sbc_ids = tuple(sbc_by_id.keys())

        serial_ports_by_device_id: dict[int, list[SerialPort]] = {}
        port_rows = self.db.execute(
            f"""
            SELECT * FROM serial_ports
            WHERE sbc_id IN ({placeholders})
            ORDER BY sbc_id, id
            """,
            sbc_ids,
        )
        for row in port_rows:
            port = SerialPort.from_row(row)
            sbc_by_id[port.sbc_id].serial_ports.append(port)
            if port.serial_device_id is not None:
                serial_ports_by_device_id.setdefault(port.serial_device_id, []).append(
                    port
                )

        if serial_ports_by_device_id:
            device_placeholders = ",".join("?" for _ in serial_ports_by_device_id)
            device_rows = self.db.execute(
                f"""
                SELECT * FROM serial_devices
                WHERE id IN ({device_placeholders})
                """,
                tuple(serial_ports_by_device_id.keys()),
            )
            for row in device_rows:
                device = SerialDevice.from_row(row)
                for port in serial_ports_by_device_id.get(device.id, []):
                    port.serial_device = device

        address_rows = self.db.execute(
            f"""
            SELECT * FROM network_addresses
            WHERE sbc_id IN ({placeholders})
            ORDER BY sbc_id, id
            """,
            sbc_ids,
        )
        for row in address_rows:
            address = NetworkAddress.from_row(row)
            sbc_by_id[address.sbc_id].network_addresses.append(address)

        power_rows = self.db.execute(
            f"""
            SELECT * FROM power_plugs
            WHERE sbc_id IN ({placeholders})
            """,
            sbc_ids,
        )
        for row in power_rows:
            plug = PowerPlug.from_row(row)
            sbc_by_id[plug.sbc_id].power_plug = plug

        sdwire_rows = self.db.execute(
            f"""
            SELECT sd.*, sa.sbc_id AS assigned_sbc_id
            FROM sdwire_devices sd
            JOIN sdwire_assignments sa ON sa.sdwire_device_id = sd.id
            WHERE sa.sbc_id IN ({placeholders})
            """,
            sbc_ids,
        )
        for row in sdwire_rows:
            sbc_by_id[row["assigned_sbc_id"]].sdwire = SDWireDevice.from_row(row)

    def list_sbcs(
        self,
        project: Optional[str] = None,
        status: Optional[Status] = None,
    ) -> list[SBC]:
        """
        List all SBCs with optional filters.

        Args:
            project: Filter by project name
            status: Filter by status

        Returns:
            List of SBC instances
        """
        sql = "SELECT * FROM sbcs WHERE 1=1"
        params = []

        if project:
            sql += " AND project = ?"
            params.append(project)

        if status:
            sql += " AND status = ?"
            params.append(status.value)

        sql += " ORDER BY name"

        rows = self.db.execute(sql, tuple(params))
        sbcs = [SBC.from_row(row) for row in rows]
        self._load_sbc_relations_batch(sbcs)
        return sbcs

    def update_sbc(
        self,
        sbc_id: int,
        name: Optional[str] = None,
        project: Optional[str] = None,
        description: Optional[str] = None,
        ssh_user: Optional[str] = None,
        status: Optional[Status] = None,
        power_cycle_delay_seconds: Optional[float] = None,
        custody_ack_required: Optional[bool] = None,
    ) -> Optional[SBC]:
        """Update SBC fields.

        ``power_cycle_delay_seconds`` accepts 0 to ``MAX_CYCLE_DELAY_SECONDS``
        to set (ValueError otherwise, before anything is written), or a
        negative value as the sentinel for "clear back to default".

        ``custody_ack_required`` (#84 §7): True makes a claim after the
        board's last release statement said ``functional: no`` need an
        acknowledgement (:meth:`claim_sbc`); False turns that off. It must
        be a bool (ValueError otherwise, before anything is written: a
        truthy string or 1 is refused, not read as on). None leaves it.
        Like every field, it is written and audited whether or not it
        differs from the stored value.
        """
        if custody_ack_required is not None and not isinstance(
            custody_ack_required, bool
        ):
            raise ValueError(
                "custody_ack_required must be true or false, not "
                f"{custody_ack_required!r}"
            )
        sbc = self.get_sbc(sbc_id)
        if not sbc:
            return None

        updates = []
        params = []
        # Human-readable per-field summaries for the audit log.
        changes: list[str] = []

        if name is not None:
            updates.append("name = ?")
            params.append(name)
            changes.append(f"name: {sbc.name!r} -> {name!r}")

        if project is not None:
            updates.append("project = ?")
            params.append(project)
            changes.append(f"project={project!r}")

        if description is not None:
            updates.append("description = ?")
            params.append(description)
            changes.append(f"description={description!r}")

        if ssh_user is not None:
            updates.append("ssh_user = ?")
            params.append(ssh_user)
            changes.append(f"ssh_user={ssh_user!r}")

        if status is not None:
            updates.append("status = ?")
            params.append(status.value)
            changes.append(f"status={status.value}")

        if power_cycle_delay_seconds is not None:
            updates.append("power_cycle_delay_seconds = ?")
            # A negative sentinel (-0 too) clears the per-SBC override; -inf
            # isn't one: it is refused with the other non-finite values.
            value = power_cycle_delay_seconds
            if (
                value != -math.inf
                and not math.isnan(value)
                and math.copysign(1.0, value) < 0
            ):
                params.append(None)
                changes.append("cycle_delay=cleared")
            else:
                from labctl.actuators.runtime import validate_cycle_delay

                # Refuse what a power cycle would refuse: a stored delay is
                # its default and floor, so it would block every cycle.
                validate_cycle_delay(power_cycle_delay_seconds)
                value = float(power_cycle_delay_seconds)
                params.append(value)
                changes.append(f"cycle_delay={value}s")

        if custody_ack_required is not None:
            updates.append("custody_ack_required = ?")
            params.append(1 if custody_ack_required else 0)
            changes.append(
                f"custody_ack_required={'true' if custody_ack_required else 'false'}"
            )

        if updates:
            updates.append("updated_at = CURRENT_TIMESTAMP")
            sql = f"UPDATE sbcs SET {', '.join(updates)} WHERE id = ?"
            params.append(sbc_id)
            self.db.execute_modify(sql, tuple(params))
            new_name = name if name else sbc.name
            detail = f"Updated SBC {sbc.name}: " + ", ".join(changes)
            self._audit_log("update", "sbc", sbc_id, new_name, detail)
            if status is not None and status != sbc.status:
                # Status history keeps every transition, set by hand too.
                self.log_status(sbc_id, status, "set by hand")

        return self.get_sbc(sbc_id)

    def delete_sbc(self, sbc_id: int, force: bool = False) -> bool:
        """
        Delete SBC and all related records.

        Args:
            sbc_id: SBC database ID
            force: If True, delete even when an active claim exists
                (the claim rows cascade-delete with the SBC).

        Returns:
            True if deleted, False if not found

        Raises:
            ClaimConflict: If an active claim exists and force=False.
        """
        sbc = self.get_sbc(sbc_id)
        if not sbc:
            return False

        if not force:
            active = self.get_active_claim(sbc.name)
            if active is not None:
                raise ClaimConflict(active)

        # Cascade delete handles related records (including claims)
        count = self.db.execute_modify("DELETE FROM sbcs WHERE id = ?", (sbc_id,))
        if count > 0:
            self._audit_log(
                "delete", "sbc", sbc_id, sbc.name, f"Deleted SBC: {sbc.name}"
            )
            return True

        return False

    # --- Serial Device Operations ---

    def create_serial_device(
        self,
        name: str,
        usb_path: str,
        vendor: Optional[str] = None,
        model: Optional[str] = None,
        serial_number: Optional[str] = None,
    ) -> SerialDevice:
        """Register a USB-serial adapter."""
        device_id = self.db.execute_insert(
            """
            INSERT INTO serial_devices (name, usb_path, vendor, model, serial_number)
            VALUES (?, ?, ?, ?, ?)
            """,
            (name, usb_path, vendor, model, serial_number),
        )
        self._audit_log(
            "create",
            "serial_device",
            device_id,
            name,
            f"Registered serial device: {name} ({usb_path})",
        )
        row = self.db.execute_one(
            "SELECT * FROM serial_devices WHERE id = ?", (device_id,)
        )
        if not row:
            raise RuntimeError(f"Failed to retrieve serial device {device_id}")
        return SerialDevice.from_row(row)

    def get_serial_device(self, device_id: int) -> Optional[SerialDevice]:
        """Get serial device by ID."""
        row = self.db.execute_one(
            "SELECT * FROM serial_devices WHERE id = ?", (device_id,)
        )
        return SerialDevice.from_row(row) if row else None

    def get_serial_device_by_name(self, name: str) -> Optional[SerialDevice]:
        """Get serial device by name."""
        row = self.db.execute_one(
            "SELECT * FROM serial_devices WHERE name = ?", (name,)
        )
        return SerialDevice.from_row(row) if row else None

    def list_serial_devices(self) -> list[SerialDevice]:
        """List all registered serial devices."""
        rows = self.db.execute("SELECT * FROM serial_devices ORDER BY name")
        return [SerialDevice.from_row(r) for r in rows]

    def rename_serial_device(
        self, device_id: int, new_name: str
    ) -> Optional[SerialDevice]:
        """Rename a serial device."""
        device = self.get_serial_device(device_id)
        if not device:
            return None
        self.db.execute_modify(
            "UPDATE serial_devices SET name = ? WHERE id = ?", (new_name, device_id)
        )
        self._audit_log(
            "update",
            "serial_device",
            device_id,
            new_name,
            f"Renamed serial device: {device.name} -> {new_name}",
        )
        return self.get_serial_device(device_id)

    def delete_serial_device(self, device_id: int) -> bool:
        """Delete a serial device. Raises ValueError if still assigned to a port."""
        device = self.get_serial_device(device_id)
        if not device:
            return False

        # Check if in use
        row = self.db.execute_one(
            "SELECT id FROM serial_ports WHERE serial_device_id = ?", (device_id,)
        )
        if row:
            raise ValueError(
                f"Serial device '{device.name}' is still assigned to a port. "
                "Remove the port assignment first."
            )

        count = self.db.execute_modify(
            "DELETE FROM serial_devices WHERE id = ?", (device_id,)
        )
        if count > 0:
            self._audit_log(
                "delete",
                "serial_device",
                device_id,
                device.name,
                f"Deleted serial device: {device.name}",
            )
            return True
        return False

    # --- Serial Port Operations ---

    def _resolve_serial_device_id(self, device_path: str) -> Optional[int]:
        """Resolve a device_path like "/dev/lab/port-2-3" to a serial_device_id.

        Returns None if the path doesn't match the /dev/lab/<name>
        convention, or no registered device has that name.
        """
        # "/dev/lab/<name>" (normalised) and bare "<name>" (legacy rows),
        # parsed as everywhere else (_lab_link_name).
        name = self._lab_link_name(device_path)
        if not name:
            return None
        row = self.db.execute_one(
            "SELECT id FROM serial_devices WHERE name = ?", (name,)
        )
        return row["id"] if row else None

    def repair_serial_port_links(self, apply: bool = False) -> list[dict]:
        """Backfill NULL `serial_device_id` on serial_ports from device_path.

        Args:
            apply: If True, perform the UPDATE. Otherwise return the
                planned changes without writing.

        Returns:
            List of dicts describing each repair: {port_id, sbc_id,
            alias, device_path, resolved_device_id, resolved_name,
            status}. Status is "repaired", "applied" (if apply=True and
            write succeeded), "unresolvable" (no matching serial_device),
            or "skipped" (FK was already set — included only if you
            query via a broader scan; this method only returns rows it
            had to consider).
        """
        rows = self.db.execute(
            "SELECT id, sbc_id, alias, device_path, serial_device_id "
            "FROM serial_ports WHERE serial_device_id IS NULL"
        )
        results: list[dict] = []
        for r in rows:
            resolved_id = self._resolve_serial_device_id(r["device_path"])
            entry = {
                "port_id": r["id"],
                "sbc_id": r["sbc_id"],
                "alias": r["alias"],
                "device_path": r["device_path"],
                "resolved_device_id": resolved_id,
                "resolved_name": None,
                "status": "unresolvable" if resolved_id is None else "repaired",
            }
            if resolved_id is not None:
                name_row = self.db.execute_one(
                    "SELECT name FROM serial_devices WHERE id = ?",
                    (resolved_id,),
                )
                entry["resolved_name"] = name_row["name"] if name_row else None
                if apply:
                    self.db.execute_modify(
                        "UPDATE serial_ports SET serial_device_id = ? WHERE id = ?",
                        (resolved_id, r["id"]),
                    )
                    entry["status"] = "applied"
            results.append(entry)
        return results

    def assign_serial_port(
        self,
        sbc_id: int,
        port_type: PortType,
        device_path: str,
        tcp_port: Optional[int] = None,
        baud_rate: int = 115200,
        alias: Optional[str] = None,
        serial_device_id: Optional[int] = None,
    ) -> SerialPort:
        """
        Assign a serial port to an SBC.

        Args:
            sbc_id: SBC ID
            port_type: Type of port (console, jtag, debug)
            device_path: Path to device (e.g., /dev/lab/port-1)
            tcp_port: TCP port for ser2net (auto-assigned if None: one
                above the highest port in use, and at least the manager's
                base_tcp_port)
            baud_rate: Baud rate (default: 115200)
            alias: Human-friendly name for this assignment
            serial_device_id: FK to serial_devices table
        """
        sbc = self.get_sbc(sbc_id)
        if not sbc:
            raise ValueError(f"SBC with ID {sbc_id} not found")

        # Validate alias uniqueness
        if alias:
            existing = self.db.execute_one(
                "SELECT id, sbc_id, port_type FROM serial_ports WHERE alias = ?",
                (alias,),
            )
            if existing and (
                existing["sbc_id"] != sbc_id or existing["port_type"] != port_type.value
            ):
                raise ValueError(f"Alias '{alias}' is already in use")

        # Validate serial device exists
        if serial_device_id:
            dev = self.db.execute_one(
                "SELECT id FROM serial_devices WHERE id = ?", (serial_device_id,)
            )
            if not dev:
                raise ValueError(f"Serial device with ID {serial_device_id} not found")
        else:
            # Auto-resolve from device_path so callers that only provide a
            # /dev/lab/<name> path (CLI without --serial-device, MCP tools,
            # REST API) still populate the two-tier link. Without this, the
            # port works at the device layer but `labctl serial list` shows
            # the adapter as unassigned. Silently leave NULL if no match —
            # paths outside /dev/lab (raw /dev/ttyUSB*, etc.) are legal.
            resolved = self._resolve_serial_device_id(device_path)
            if resolved is not None:
                serial_device_id = resolved

        # Auto-assign TCP port if not specified
        if tcp_port is None:
            tcp_port = self.next_tcp_port()
            if not 1 <= tcp_port <= 65535:
                # Re-assigning a port that holds the highest TCP port: keep it.
                own = self.db.execute_one(
                    "SELECT tcp_port FROM serial_ports"
                    " WHERE sbc_id = ? AND port_type = ?",
                    (sbc_id, port_type.value),
                )
                if not (own and own["tcp_port"]):
                    raise ValueError(
                        f"No TCP port left to auto-assign (next would be "
                        f"{tcp_port}); pass one explicitly"
                    )
                tcp_port = own["tcp_port"]
        else:
            # A whole number, or one written as text ("4000" from JSON or
            # YAML); not a bool (YAML "yes") or a float.
            if isinstance(tcp_port, str) and tcp_port.strip().isdigit():
                tcp_port = int(tcp_port)
            if isinstance(tcp_port, bool) or not isinstance(tcp_port, int):
                raise ValueError(f"TCP port {tcp_port!r} is not a whole number")
            if not 1 <= tcp_port <= 65535:
                raise ValueError(f"TCP port {tcp_port} is out of range (1-65535)")
            # ser2net serves one port per TCP port, and a board given another
            # board's TCP port would reach that board's console past its
            # claim (D013).
            taken = self.db.execute_one(
                "SELECT 1 FROM serial_ports WHERE tcp_port = ?"
                " AND NOT (sbc_id = ? AND port_type = ?)",
                (tcp_port, sbc_id, port_type.value),
            )
            if taken:
                raise ValueError(f"TCP port {tcp_port} is already in use")

        # Atomic upsert
        self.db.execute_insert(
            """
            INSERT INTO serial_ports
                (sbc_id, port_type, device_path, tcp_port, baud_rate, alias, serial_device_id)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (sbc_id, port_type) DO UPDATE SET
                device_path = excluded.device_path,
                tcp_port = excluded.tcp_port,
                baud_rate = excluded.baud_rate,
                alias = excluded.alias,
                serial_device_id = excluded.serial_device_id
            """,  # noqa: E501
            (
                sbc_id,
                port_type.value,
                device_path,
                tcp_port,
                baud_rate,
                alias,
                serial_device_id,
            ),
        )

        row = self.db.execute_one(
            "SELECT * FROM serial_ports WHERE sbc_id = ? AND port_type = ?",
            (sbc_id, port_type.value),
        )
        if not row:
            raise RuntimeError(f"Failed to retrieve serial port for {sbc.name}")

        # The port's own id, read back: when the upsert updated an existing
        # port, lastrowid is not its id (0 on a fresh connection), and
        # custody finds a board's port rows by id.
        details = f"Assigned {port_type.value} port {device_path} to {sbc.name}"
        if alias:
            details += f" (alias: {alias})"
        self._audit_log(
            "assign", "serial_port", row["id"], sbc.name, details, sbc_id=sbc_id
        )
        return SerialPort.from_row(row)

    def remove_serial_port(self, sbc_id: int, port_type: PortType) -> bool:
        """Remove a serial port assignment."""
        sbc = self.get_sbc(sbc_id)
        if not sbc:
            return False

        count = self.db.execute_modify(
            "DELETE FROM serial_ports WHERE sbc_id = ? AND port_type = ?",
            (sbc_id, port_type.value),
        )

        if count > 0:
            self._audit_log(
                "remove",
                "serial_port",
                None,
                sbc.name,
                f"Removed {port_type.value} port from {sbc.name}",
                sbc_id=sbc_id,
            )
            return True

        return False

    def get_serial_port(self, sbc_id: int, port_type: PortType) -> Optional[SerialPort]:
        """The SBC's port of this type, or None."""
        row = self.db.execute_one(
            "SELECT * FROM serial_ports WHERE sbc_id = ? AND port_type = ?",
            (sbc_id, port_type.value),
        )
        if not row:
            return None
        port = SerialPort.from_row(row)
        self._load_serial_device(port)
        return port

    def list_serial_ports(self) -> list[SerialPort]:
        """List all serial port assignments."""
        rows = self.db.execute("SELECT * FROM serial_ports ORDER BY sbc_id, port_type")
        ports = [SerialPort.from_row(r) for r in rows]
        for port in ports:
            self._load_serial_device(port)
        return ports

    def get_serial_port_by_alias(self, alias: str) -> Optional[SerialPort]:
        """Get a serial port assignment by its alias."""
        row = self.db.execute_one(
            "SELECT * FROM serial_ports WHERE alias = ?", (alias,)
        )
        if not row:
            return None
        port = SerialPort.from_row(row)
        self._load_serial_device(port)
        return port

    def next_tcp_port(self) -> int:
        """Next TCP port to auto-assign: one above the highest in use, and
        never below ``base_tcp_port``."""
        base_port = self.base_tcp_port
        row = self.db.execute_one("SELECT MAX(tcp_port) as max_port FROM serial_ports")
        if row and row["max_port"]:
            return max(row["max_port"] + 1, base_port)
        return base_port

    # --- Network Address Operations ---

    def set_network_address(
        self,
        sbc_id: int,
        address_type: AddressType,
        ip_address: str,
        mac_address: Optional[str] = None,
        hostname: Optional[str] = None,
    ) -> NetworkAddress:
        """Set network address for an SBC."""
        sbc = self.get_sbc(sbc_id)
        if not sbc:
            raise ValueError(f"SBC with ID {sbc_id} not found")

        # Atomic upsert
        self.db.execute_insert(
            """
            INSERT INTO network_addresses
                (sbc_id, address_type, ip_address, mac_address, hostname)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT (sbc_id, address_type) DO UPDATE SET
                ip_address = excluded.ip_address,
                mac_address = excluded.mac_address,
                hostname = excluded.hostname
            """,
            (sbc_id, address_type.value, ip_address, mac_address, hostname),
        )

        row = self.db.execute_one(
            "SELECT * FROM network_addresses WHERE sbc_id = ? AND address_type = ?",
            (sbc_id, address_type.value),
        )
        if not row:
            raise RuntimeError(f"Failed to retrieve network address for {sbc.name}")
        # The address's own id, read back: on an update lastrowid isn't it.
        self._audit_log(
            "set",
            "network_address",
            row["id"],
            sbc.name,
            f"Set {address_type.value} address {ip_address} for {sbc.name}",
            sbc_id=sbc_id,
        )
        return NetworkAddress.from_row(row)

    def remove_network_address(self, sbc_id: int, address_type: AddressType) -> bool:
        """Remove network address from an SBC."""
        count = self.db.execute_modify(
            "DELETE FROM network_addresses WHERE sbc_id = ? AND address_type = ?",
            (sbc_id, address_type.value),
        )
        if count:
            self._audit_removal(
                "network_address", sbc_id, f"{address_type.value} address"
            )
        return count > 0

    def _audit_removal(self, entity_type: str, sbc_id: int, what: str) -> None:
        """Record that ``what`` was removed from an SBC (#57)."""
        sbc = self.get_sbc(sbc_id)
        name = sbc.name if sbc else str(sbc_id)
        audit.emit(
            self.db,
            action="remove",
            entity_type=entity_type,
            entity_name=name,
            details={"message": f"Removed {what} from {name}", "sbc_id": sbc_id},
        )

    # --- Power Plug Operations ---

    def assign_power_plug(
        self,
        sbc_id: int,
        plug_type: PlugType,
        address: str,
        plug_index: int = 1,
    ) -> PowerPlug:
        """Assign a power plug to an SBC."""
        sbc = self.get_sbc(sbc_id)
        if not sbc:
            raise ValueError(f"SBC with ID {sbc_id} not found")

        # Atomic upsert
        self.db.execute_insert(
            """
            INSERT INTO power_plugs (sbc_id, plug_type, address, plug_index)
            VALUES (?, ?, ?, ?)
            ON CONFLICT (sbc_id) DO UPDATE SET
                plug_type = excluded.plug_type,
                address = excluded.address,
                plug_index = excluded.plug_index
            """,
            (sbc_id, plug_type.value, address, plug_index),
        )

        row = self.db.execute_one(
            "SELECT * FROM power_plugs WHERE sbc_id = ?", (sbc_id,)
        )
        if not row:
            raise RuntimeError(f"Failed to retrieve power plug for {sbc.name}")
        # The plug's own id, read back: on an update lastrowid isn't it (0
        # on a fresh connection), as for serial ports.
        self._audit_log(
            "assign",
            "power_plug",
            row["id"],
            sbc.name,
            f"Assigned {plug_type.value} plug {address} to {sbc.name}",
            sbc_id=sbc_id,
        )
        return PowerPlug.from_row(row)

    def remove_power_plug(self, sbc_id: int) -> bool:
        """Remove power plug assignment from an SBC."""
        count = self.db.execute_modify(
            "DELETE FROM power_plugs WHERE sbc_id = ?", (sbc_id,)
        )
        if count:
            self._audit_removal("power_plug", sbc_id, "power plug")
        return count > 0

    # --- SDWire Device Operations ---

    def create_sdwire_device(
        self,
        name: str,
        serial_number: str,
        device_type: str = "sdwirec",
    ) -> SDWireDevice:
        """Register an SDWire SD card multiplexer device."""
        device_id = self.db.execute_insert(
            """INSERT INTO sdwire_devices (name, serial_number, device_type)
               VALUES (?, ?, ?)""",
            (name, serial_number, device_type),
        )
        self._audit_log(
            "create",
            "sdwire_device",
            device_id,
            name,
            f"Registered SDWire device: {name} ({serial_number})",
        )
        row = self.db.execute_one(
            "SELECT * FROM sdwire_devices WHERE id = ?", (device_id,)
        )
        if not row:
            raise RuntimeError(f"Failed to retrieve SDWire device {device_id}")
        return SDWireDevice.from_row(row)

    def get_sdwire_device(self, device_id: int) -> Optional[SDWireDevice]:
        """Get SDWire device by ID."""
        row = self.db.execute_one(
            "SELECT * FROM sdwire_devices WHERE id = ?", (device_id,)
        )
        return SDWireDevice.from_row(row) if row else None

    def get_sdwire_device_by_name(self, name: str) -> Optional[SDWireDevice]:
        """Get SDWire device by name."""
        row = self.db.execute_one(
            "SELECT * FROM sdwire_devices WHERE name = ?", (name,)
        )
        return SDWireDevice.from_row(row) if row else None

    def list_sdwire_devices(self) -> list[SDWireDevice]:
        """List all registered SDWire devices."""
        rows = self.db.execute("SELECT * FROM sdwire_devices ORDER BY name")
        return [SDWireDevice.from_row(r) for r in rows]

    def delete_sdwire_device(self, device_id: int) -> bool:
        """Delete an SDWire device. Raises ValueError if still assigned."""
        device = self.get_sdwire_device(device_id)
        if not device:
            return False

        row = self.db.execute_one(
            "SELECT id FROM sdwire_assignments WHERE sdwire_device_id = ?", (device_id,)
        )
        if row:
            raise ValueError(
                f"SDWire device '{device.name}' is still assigned to an SBC. "
                "Unassign it first."
            )

        count = self.db.execute_modify(
            "DELETE FROM sdwire_devices WHERE id = ?", (device_id,)
        )
        if count > 0:
            self._audit_log(
                "delete",
                "sdwire_device",
                device_id,
                device.name,
                f"Deleted SDWire device: {device.name}",
            )
            return True
        return False

    def sbcs_sharing_hardware(
        self,
        *,
        plug: Optional[tuple[str, str, int]] = None,
        sdwire_device_id: Optional[int] = None,
        serial_device_path: Optional[str] = None,
        serial_device_id: Optional[int] = None,
        tcp_port: Optional[int] = None,
    ) -> list[str]:
        """Names of SBCs already wired to this plug outlet (type, address,
        index), SDWire device or serial device path. Nothing in the schema
        stops two boards sharing one, so a claim check on a new assignment
        has to cover the boards that have it already (D013)."""
        return sorted(
            self._sbcs_on_hardware(
                plug=plug,
                sdwire_device_id=sdwire_device_id,
                serial_device_path=serial_device_path,
                serial_device_id=serial_device_id,
                tcp_port=tcp_port,
            ).values()
        )

    def _sbcs_on_hardware(
        self,
        *,
        plug: Optional[tuple[str, str, int]] = None,
        sdwire_device_id: Optional[int] = None,
        serial_device_path: Optional[str] = None,
        serial_device_id: Optional[int] = None,
        tcp_port: Optional[int] = None,
    ) -> dict[int, str]:
        """:meth:`sbcs_sharing_hardware`'s boards: their names by id."""
        boards: dict[int, str] = {}
        if plug is not None:
            wanted = outlet_key(*plug)
            # SQL narrows to the plug type only: SQLite's trim()/lower()
            # don't match str.strip()/lower() (tabs, newlines, non-ASCII),
            # so the address is compared through outlet_key in Python.
            rows = self.db.execute(
                "SELECT s.id, s.name, p.plug_type, p.address, p.plug_index"
                " FROM power_plugs p JOIN sbcs s ON s.id = p.sbc_id"
                " WHERE p.plug_type = ?",
                (wanted[0],),
            )
            boards.update(
                (r["id"], r["name"])
                for r in rows
                if outlets_overlap(
                    wanted, outlet_key(r["plug_type"], r["address"], r["plug_index"])
                )
            )
        if sdwire_device_id is not None:
            rows = self.db.execute(
                "SELECT s.id, s.name FROM sdwire_assignments a"
                " JOIN sbcs s ON s.id = a.sbc_id WHERE a.sdwire_device_id = ?",
                (sdwire_device_id,),
            )
            boards.update((r["id"], r["name"]) for r in rows)
        if serial_device_path is not None or serial_device_id is not None:
            wanted = self._serial_identity(serial_device_path, serial_device_id)
            rows = self.db.execute(
                "SELECT s.id, s.name, p.device_path, p.serial_device_id"
                " FROM serial_ports p JOIN sbcs s ON s.id = p.sbc_id"
            )
            boards.update(
                (r["id"], r["name"])
                for r in rows
                if wanted
                & self._serial_identity(r["device_path"], r["serial_device_id"])
            )
        if tcp_port is not None:
            # One ser2net TCP port is one console, whatever the device path
            # says (rows saved before assignment refused duplicates).
            rows = self.db.execute(
                "SELECT s.id, s.name FROM serial_ports p JOIN sbcs s ON s.id = p.sbc_id"
                " WHERE p.tcp_port = ?",
                (tcp_port,),
            )
            boards.update((r["id"], r["name"]) for r in rows)
        return boards

    def sbcs_sharing(self, **hardware: Any) -> list[SBC]:
        """The SBCs :meth:`sbcs_sharing_hardware` names, by name. Loaded by
        id: a board renamed meanwhile is still found, and one that took its
        name isn't taken for it (#97)."""
        found = (self.get_sbc(i) for i in self._sbcs_on_hardware(**hardware))
        return sorted((b for b in found if b is not None), key=lambda b: b.name)

    def record_outlet_switch(
        self,
        plug,
        state: str,
        at: Optional[datetime] = None,
        off_for: Optional[float] = None,
    ) -> None:
        """Record that labctl switched ``plug``'s outlet ``state`` (``"off"``
        or ``"on"``) at ``at`` (default now), for the cycle delay between a
        separate power-off and power-on (#141, D027). Boards sharing the
        outlet share the row (:func:`outlet_key`). ``off_for`` is the
        seconds an off asked the outlet to stay off (a cycle's delay; None
        for a plain power-off): a power-on in between waits for it too."""
        if state not in ("off", "on"):
            raise ValueError(f"state must be 'off' or 'on', not {state!r}")
        plug_type, address, index = plug_outlet_key(plug)
        when = timeutil.to_db(at or timeutil.now())
        if state == "off":
            self.db.execute_modify(
                "INSERT INTO outlet_switches"
                " (plug_type, address, plug_index, off_at, off_for)"
                " VALUES (?, ?, ?, ?, ?) ON CONFLICT (plug_type, address, plug_index)"
                " DO UPDATE SET off_at = excluded.off_at, off_for = excluded.off_for",
                (plug_type, address, index, when, off_for),
            )
            return
        self.db.execute_modify(
            "INSERT INTO outlet_switches (plug_type, address, plug_index, on_at)"
            " VALUES (?, ?, ?, ?) ON CONFLICT (plug_type, address, plug_index)"
            " DO UPDATE SET on_at = excluded.on_at",
            (plug_type, address, index, when),
        )

    def end_outlet_hold(self, plug, off_at: datetime) -> None:
        """Clear the ``off_for`` of ``plug``'s outlet's power-off at
        ``off_at``: the cycle that sent it is over (#141, D027). A newer
        off (another cycle) keeps its own."""
        self.db.execute_modify(
            "UPDATE outlet_switches SET off_for = NULL"
            " WHERE plug_type = ? AND address = ? AND plug_index = ?"
            " AND off_at = ?",
            (*plug_outlet_key(plug), timeutil.to_db(off_at)),
        )

    def outlet_off_pending(self, plug) -> Optional[datetime]:
        """When ``plug``'s outlet was last switched off, if no power-on of
        it has been confirmed since; else None (#141, D027). See
        :meth:`outlet_pending_off`."""
        pending = self.outlet_pending_off(plug)
        return pending[0] if pending else None

    def outlet_pending_off(self, plug) -> Optional[tuple[datetime, Optional[float]]]:
        """``(off_at, off_for)`` of ``plug``'s outlet's last power-off, if no
        power-on of it has been confirmed since; else None (#141, D027).
        ``off_for`` is the seconds that off asked the outlet to stay off
        (None: a plain power-off).

        An off counts if it switched this outlet (:func:`outlets_overlap`:
        an index below 1 is the whole device). An on counts if it switched
        this outlet on: one of this outlet, or of the whole device (an on of
        one outlet doesn't switch on the whole device)."""
        wanted = plug_outlet_key(plug)
        rows = self.db.execute(
            "SELECT plug_index, off_at, off_for, on_at FROM outlet_switches"
            " WHERE plug_type = ? AND address = ?",
            wanted[:2],
        )
        last_off = last_on = None
        off_for = None
        for r in rows:
            key = (*wanted[:2], r["plug_index"])
            off = timeutil.from_db(r["off_at"])
            if off is not None and outlets_overlap(wanted, key):
                if last_off is None or off > last_off:
                    last_off, off_for = off, r["off_for"]
            on = timeutil.from_db(r["on_at"])
            if on is not None and (r["plug_index"] == wanted[2] or r["plug_index"] < 1):
                last_on = on if last_on is None else max(last_on, on)
        if last_off is None or (last_on is not None and last_on >= last_off):
            return None
        return last_off, off_for

    def sbcs_sharing_hardware_with(self, sbc_name: str) -> list[str]:
        """Other SBCs wired to any of ``sbc_name``'s plug outlet, SDWire,
        serial devices or relay channels: acting on one acts on the other,
        so a claim on either covers both (D013)."""
        return sorted(set().union(*self.hardware_sharers(sbc_name).values()))

    def hardware_sharers(self, sbc_name: str) -> dict[str, set[str]]:
        """The other SBCs sharing each kind of ``sbc_name``'s hardware.

        The keys: ``plug`` (its plug outlet), ``sdwire`` (its SDWire),
        ``serial`` (a serial device or console port) and ``relay`` (a relay
        channel). Each value is the set of other boards wired to it (empty
        for an unknown board).
        """
        shared: dict[str, set[str]] = {
            "plug": set(),
            "sdwire": set(),
            "serial": set(),
            "relay": set(),
        }
        sbc = self.get_sbc_by_name(sbc_name)
        if sbc is None:
            return shared
        if sbc.power_plug is not None:
            plug = sbc.power_plug
            shared["plug"].update(
                self.sbcs_sharing_hardware(
                    plug=(plug.plug_type.value, plug.address, plug.plug_index)
                )
            )
        row = self.db.execute_one(
            "SELECT sdwire_device_id FROM sdwire_assignments WHERE sbc_id = ?",
            (sbc.id,),
        )
        if row:
            shared["sdwire"].update(
                self.sbcs_sharing_hardware(sdwire_device_id=row["sdwire_device_id"])
            )
        for port in sbc.serial_ports:
            shared["serial"].update(
                self.sbcs_sharing_hardware(
                    serial_device_path=port.device_path,
                    serial_device_id=port.serial_device_id,
                    tcp_port=port.tcp_port,
                )
            )
        channel_ids = {b.actuator_channel_id for b in self.list_bindings(sbc_id=sbc.id)}
        if channel_ids:
            for b in self.list_bindings(
                channel_ids=self.channels_on_same_device(channel_ids)
            ):
                shared["relay"].add(b.sbc_name)
        for names in shared.values():
            names.discard(sbc_name)
            names.discard(None)
        return shared

    def sbcs_using_serial_links(self, link_names: Optional[Iterable[str]]) -> list[str]:
        """Names of SBCs with a serial port that reaches its adapter through
        one of these ``/dev/lab/<name>`` links (None: any link): assigned by
        that path (or a bare legacy ``<name>``), or linked to the registered
        adapter of that name. A port assigned by another path
        (``/dev/ttyUSB0``, ``/dev/serial/by-id/...``) doesn't use a link."""
        wanted = None if link_names is None else set(link_names)
        if wanted is not None and not wanted:
            return []
        rows = self.db.execute(
            "SELECT s.name, p.device_path, d.name AS device_name"
            " FROM serial_ports p JOIN sbcs s ON s.id = p.sbc_id"
            " LEFT JOIN serial_devices d ON d.id = p.serial_device_id"
        )
        names: set[str] = set()
        for r in rows:
            link = self._lab_link_name(r["device_path"])
            used = {n for n in (link, r["device_name"]) if n}
            if used and (wanted is None or used & wanted):
                names.add(r["name"])
        return sorted(names)

    @staticmethod
    def _lab_link_name(device_path: Optional[str]) -> Optional[str]:
        """The ``<name>`` of a ``/dev/lab/<name>`` path (normalised first,
        so ``/dev//lab/./x`` and ``//dev/lab/x`` count), a bare legacy
        ``<name>``, or None for any other path."""
        if not device_path:
            return None
        if "/" not in device_path:
            return device_path
        if not device_path.startswith("/"):
            return None
        path = "/" + os.path.normpath(device_path).lstrip("/")
        prefix = "/dev/lab/"
        if path.startswith(prefix) and "/" not in path[len(prefix) :]:
            return path[len(prefix) :] or None
        return None

    def _serial_identity(
        self, device_path: Optional[str], serial_device_id: Optional[int]
    ) -> set:
        """Keys naming a serial adapter: its registered device (given, or
        from a ``/dev/lab/<name>`` path) and its path with symlinks resolved
        (``/dev/lab/port-1``, ``/dev/ttyUSB0`` and ``/dev/serial/by-id/...``
        for one adapter all resolve to the same node)."""
        keys: set = set()
        if serial_device_id is None and device_path:
            serial_device_id = self._resolve_serial_device_id(device_path)
        if serial_device_id is not None:
            keys.add(("device", serial_device_id))
        if device_path:
            keys.add(("path", os.path.realpath(device_path)))
        return keys

    def channels_on_same_device(self, channel_ids: Iterable[int]) -> set[int]:
        """``channel_ids`` plus the same-index channels of any other
        actuator record for the same relay board (nothing stops two records
        naming one). Records match by device path after resolving symlinks
        (``/dev/lab/relay-a`` and the ``/dev/ttyUSB0`` it points to), or by
        USB serial number with VID/PID. Records identified only by VID/PID can't be told
        apart from other boards of the same model and aren't matched."""
        ids = set(channel_ids)
        if not ids:
            return ids
        by_channel = {
            c.id: (a, c.channel_index)
            for a in self.list_actuators()
            for c in a.channels
        }

        def identity(actuator) -> set:
            keys = set()
            if actuator.device_path:
                keys.add(("path", os.path.realpath(actuator.device_path)))
            # Cheap USB-serial chips often share placeholder serial
            # numbers, so a serial number only identifies a board together
            # with its VID/PID.
            if actuator.serial_no and actuator.vid and actuator.pid:
                keys.add(
                    (
                        "serial",
                        _norm_usb_id(actuator.vid),
                        _norm_usb_id(actuator.pid),
                        actuator.serial_no.strip(),
                    )
                )
            return keys

        # Repeat until stable: a record may share its path with one record
        # and its serial number with another.
        while True:
            wanted = {
                (key, by_channel[cid][1])
                for cid in ids
                if cid in by_channel
                for key in identity(by_channel[cid][0])
            }
            found = {
                cid
                for cid, (actuator, index) in by_channel.items()
                if any((key, index) in wanted for key in identity(actuator))
            }
            if found <= ids:
                return ids
            ids |= found

    def assign_sdwire(self, sbc_id: int, sdwire_device_id: int) -> None:
        """Assign an SDWire device to an SBC.

        Recorded each time, also when the board already had this device
        (someone did it, and custody counts it). The row says which device
        the board had before (``previous_device_id``, None: none), so that
        only a real change starts the board's card history anew
        (:meth:`_sdwire_given_at`, #98). So does ``created_at``, in case
        the row can't be recorded (#96): to the millisecond, as the
        activity it is compared with.
        """
        sbc = self.get_sbc(sbc_id)
        if not sbc:
            raise ValueError(f"SBC with ID {sbc_id} not found")

        device = self.get_sdwire_device(sdwire_device_id)
        if not device:
            raise ValueError(f"SDWire device with ID {sdwire_device_id} not found")

        with self.db.connect() as conn:
            # Under the write lock, so the previous device is the one this
            # replaces.
            self._begin_write(conn)
            row = conn.execute(
                "SELECT sdwire_device_id FROM sdwire_assignments WHERE sbc_id = ?",
                (sbc_id,),
            ).fetchone()
            conn.execute(
                "INSERT INTO sdwire_assignments"
                " (sbc_id, sdwire_device_id, created_at)"
                " VALUES (?, ?, ?) ON CONFLICT (sbc_id)"
                " DO UPDATE SET created_at = CASE"
                " WHEN sdwire_device_id = excluded.sdwire_device_id"
                " THEN created_at ELSE excluded.created_at END,"
                " sdwire_device_id = excluded.sdwire_device_id",
                (sbc_id, sdwire_device_id, timeutil.to_db_ms(timeutil.now())),
            )
        previous = row["sdwire_device_id"] if row else None

        message = f"Assigned SDWire '{device.name}' to {sbc.name}"
        if previous == sdwire_device_id:
            message += " (it already had it)"
        audit.emit(
            self.db,
            action="assign",
            entity_type="sdwire",
            entity_id=sdwire_device_id,
            entity_name=sbc.name,
            details={
                "message": message,
                "sbc_id": sbc_id,
                "previous_device_id": previous,
            },
        )

    def unassign_sdwire(self, sbc_id: int) -> bool:
        """Remove SDWire assignment from an SBC."""
        count = self.db.execute_modify(
            "DELETE FROM sdwire_assignments WHERE sbc_id = ?", (sbc_id,)
        )
        if count:
            self._audit_removal("sdwire", sbc_id, "SDWire assignment")
        return count > 0

    # --- Status Log ---

    def update_power_observation(
        self,
        sbc_id: int,
        power_state: Optional[str],
    ) -> None:
        """Record the daemon's most recent power observation for an SBC.

        Stamps `last_power_at` with the current time even when the
        observed state hasn't changed, so `status --fast` can report
        freshness. A `power_state` of None records "unknown" so callers
        can distinguish "no plug / never observed" (NULL in the column)
        from "observed but indeterminate".
        """
        normalized = (power_state or "unknown").lower()
        if normalized not in {"on", "off", "unknown"}:
            normalized = "unknown"
        self.db.execute_modify(
            """
            UPDATE sbcs
            SET last_power_state = ?,
                last_power_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (normalized, sbc_id),
        )

    def record_status(
        self, sbc_id: int, status: Status, details: Optional[str] = None
    ) -> None:
        """Store a status the health checks observed, and its history row.

        Not an activity event: a status is an observation, not an action
        (#57), and status_log keeps every transition. Setting a status by
        hand goes through update_sbc, which records both.
        """
        if self.db.execute_modify(
            "UPDATE sbcs SET status = ?, updated_at = CURRENT_TIMESTAMP"
            " WHERE id = ?",
            (status.value, sbc_id),
        ):  # not for a board deleted since it was checked
            self.log_status(sbc_id, status, details)

    def log_status(
        self,
        sbc_id: int,
        status: Status,
        details: Optional[str] = None,
    ) -> int:
        """
        Log a status change to the status_log table.

        Args:
            sbc_id: ID of the SBC
            status: New status value
            details: Optional details about the status change

        Returns:
            ID of the inserted log entry
        """
        return self.db.execute_insert(
            """
            INSERT INTO status_log (sbc_id, status, details)
            VALUES (?, ?, ?)
            """,
            (sbc_id, status.value, details),
        )

    def get_status_history(
        self,
        sbc_id: Optional[int] = None,
        limit: int = 100,
    ) -> list[dict]:
        """
        Get status history for an SBC or all SBCs.

        Args:
            sbc_id: Optional SBC ID to filter by
            limit: Maximum number of entries to return

        Returns:
            List of status log entries as dictionaries
        """
        if sbc_id:
            rows = self.db.execute(
                """
                SELECT sl.id, sl.sbc_id, s.name as sbc_name, sl.status,
                       sl.details, sl.logged_at
                FROM status_log sl
                JOIN sbcs s ON sl.sbc_id = s.id
                WHERE sl.sbc_id = ?
                ORDER BY sl.logged_at DESC
                LIMIT ?
                """,
                (sbc_id, limit),
            )
        else:
            rows = self.db.execute(
                """
                SELECT sl.id, sl.sbc_id, s.name as sbc_name, sl.status,
                       sl.details, sl.logged_at
                FROM status_log sl
                JOIN sbcs s ON sl.sbc_id = s.id
                ORDER BY sl.logged_at DESC
                LIMIT ?
                """,
                (limit,),
            )

        return [
            {
                "id": row["id"],
                "sbc_id": row["sbc_id"],
                "sbc_name": row["sbc_name"],
                "status": row["status"],
                "details": row["details"],
                "logged_at": timeutil.db_iso(row["logged_at"]),
            }
            for row in rows
        ]

    # Rows one prune transaction deletes at most: the first prune after an
    # upgrade may have years of history, and each batch holds the write
    # lock only briefly.
    PRUNE_BATCH = 5000

    def cleanup_old_status_logs(
        self, retention_days: int, *, batch_size: Optional[int] = None
    ) -> int:
        """
        Delete status log entries older than retention period.

        Rows that readers still need are kept whatever their age: for each
        SBC, the newest row of each status (``get_uptime``'s "last online"
        and "last offline", so a board stable for longer than the retention
        keeps its uptime) and the newest row before the cutoff (the status
        in effect when the kept history starts, which the 24-hour uptime
        figure starts from).

        Rows are deleted in transactions of at most ``batch_size``
        (default PRUNE_BATCH), the keep rules applied afresh each time.

        Args:
            retention_days: Number of days to retain status logs
            batch_size: Rows per delete transaction

        Returns:
            Number of deleted entries
        """
        cutoff = f"-{int(retention_days)} days"
        batch = batch_size or self.PRUNE_BATCH
        # The monitor calls this hourly, and the rows always kept are past
        # the cutoff, so "anything past the cutoff?" is nearly always yes.
        # Instead, remember the table's state after the last prune with
        # this retention: the newest row id, the number of rows past the
        # cutoff (an index count) and the total. If none changed, nothing
        # can have become deletable: no row has aged past the cutoff, no
        # new row has replaced a kept one as its board's newest for its
        # status, and no rows were deleted meanwhile (e.g. with a removed
        # board) that ageing could have made up for. The DELETE is skipped.
        state = self._status_log_state(cutoff)
        if state[1] == 0 or (retention_days, state) == self._prune_state:
            self._prune_state = (retention_days, state)
            return 0
        deleted = 0
        while True:
            # A plain DELETE (not WITH ... DELETE): sqlite3 reports
            # rowcount only for statements that start with DELETE.
            count = self.db.execute_modify(
                """
                DELETE FROM status_log WHERE id IN (
                  SELECT id FROM status_log
                  WHERE logged_at < datetime('now', ?)
                    AND id NOT IN (
                      SELECT id FROM (
                          SELECT id, ROW_NUMBER() OVER (
                              PARTITION BY sbc_id, status
                              ORDER BY logged_at DESC, id DESC
                          ) AS rn
                          FROM status_log
                      ) WHERE rn = 1
                      UNION
                      SELECT id FROM (
                          SELECT id, ROW_NUMBER() OVER (
                              PARTITION BY sbc_id ORDER BY logged_at DESC, id DESC
                          ) AS rn
                          FROM status_log
                          WHERE logged_at < datetime('now', ?)
                      ) WHERE rn = 1
                    )
                  ORDER BY logged_at, id
                  LIMIT ?
                )
                """,
                (cutoff, cutoff, batch),
            )
            deleted += count
            if count < batch:
                break
        self._prune_state = (retention_days, self._status_log_state(cutoff))
        return deleted

    def _status_log_state(self, cutoff: str) -> tuple:
        """(newest id, rows older than ``cutoff``, all rows)."""
        row = self.db.execute_one(
            "SELECT (SELECT MAX(id) FROM status_log) AS top,"
            " (SELECT COUNT(*) FROM status_log"
            "  WHERE logged_at < datetime('now', ?)) AS old,"
            " (SELECT COUNT(*) FROM status_log) AS total",
            (cutoff,),
        )
        return (row["top"], row["old"], row["total"])

    def get_uptime(self, sbc_id: int) -> Optional[dict]:
        """
        Calculate uptime statistics for an SBC.

        Calculates the current uptime (time since last transition to online)
        and total uptime over the last 24 hours.

        Args:
            sbc_id: ID of the SBC

        Returns:
            Dictionary with uptime statistics, or None if no history
        """
        from datetime import timedelta

        # status_log.logged_at is SQLite's CURRENT_TIMESTAMP (UTC); parsed
        # and compared as aware UTC (#65). A malformed value (it would sort
        # after every real one) is left out of every query.
        valid = "logged_at GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]*'"

        # Get last online transition
        last_online_row = self.db.execute_one(
            f"""
            SELECT id, logged_at FROM status_log
            WHERE sbc_id = ? AND status = 'online' AND {valid}
            ORDER BY logged_at DESC, id DESC
            LIMIT 1
            """,
            (sbc_id,),
        )

        # Get last offline transition
        last_offline_row = self.db.execute_one(
            f"""
            SELECT id, logged_at FROM status_log
            WHERE sbc_id = ? AND status IN ('offline', 'error') AND {valid}
            ORDER BY logged_at DESC, id DESC
            LIMIT 1
            """,
            (sbc_id,),
        )

        # Get current SBC status
        sbc = self.get_sbc(sbc_id)
        if not sbc:
            return None

        result = {
            "sbc_id": sbc_id,
            "sbc_name": sbc.name,
            "current_status": sbc.status.value,
            "current_uptime_seconds": 0,
            "current_uptime_formatted": "0s",
            "uptime_24h_percent": 0.0,
        }

        # Whole seconds, as status_log rows are, so the 24h window starts
        # exactly at a row boundary.
        now = timeutil.now().replace(microsecond=0)

        # Calculate current uptime if online
        if sbc.status == Status.ONLINE and last_online_row:
            last_online = timeutil.from_db(last_online_row["logged_at"])
            # Check if we went offline after going online
            if last_offline_row:
                last_offline = timeutil.from_db(last_offline_row["logged_at"])
                # Same second (CURRENT_TIMESTAMP's resolution): the row
                # logged later, i.e. with the higher id, is the newer one.
                offline_is_newer = (last_offline, last_offline_row["id"]) > (
                    last_online,
                    last_online_row["id"],
                )
                if offline_is_newer:
                    # We're currently offline
                    result["current_uptime_seconds"] = 0
                else:
                    # We're online since last_online
                    uptime = (now - last_online).total_seconds()
                    result["current_uptime_seconds"] = int(uptime)
            else:
                # Never went offline
                uptime = (now - last_online).total_seconds()
                result["current_uptime_seconds"] = int(uptime)

            result["current_uptime_formatted"] = self._format_duration(
                result["current_uptime_seconds"]
            )

        # Calculate 24h uptime percentage, starting from the status in
        # effect 24 hours ago (the newest row before then), so a board that
        # has been stable for longer counts as up or down the whole time.
        day_ago = now - timedelta(hours=24)
        day_ago_text = timeutil.to_db_s(day_ago)
        before = self.db.execute_one(
            f"""
            SELECT status FROM status_log
            WHERE sbc_id = ? AND logged_at < ? AND {valid}
            ORDER BY logged_at DESC, id DESC
            LIMIT 1
            """,
            (sbc_id, day_ago_text),
        )
        rows = self.db.execute(
            f"""
            SELECT status, logged_at FROM status_log
            WHERE sbc_id = ? AND logged_at >= ? AND {valid}
            ORDER BY logged_at ASC, id ASC
            """,
            (sbc_id, day_ago_text),
        )

        if rows or before:
            online_seconds = 0
            prev_status = before["status"] if before else None
            prev_time = day_ago

            for row in rows:
                status = row["status"]
                time_str = row["logged_at"]
                log_time = timeutil.from_db(time_str)

                if prev_status == "online":
                    online_seconds += (log_time - prev_time).total_seconds()

                prev_status = status
                prev_time = log_time

            # Account for current status until now
            if prev_status == "online":
                online_seconds += (now - prev_time).total_seconds()

            total_seconds = 24 * 60 * 60
            result["uptime_24h_percent"] = round(
                (online_seconds / total_seconds) * 100, 2
            )

        return result

    def _format_duration(self, seconds: int) -> str:
        """Format duration in seconds to human-readable string."""
        if seconds < 60:
            return f"{seconds}s"
        elif seconds < 3600:
            m = seconds // 60
            s = seconds % 60
            return f"{m}m {s}s"
        elif seconds < 86400:
            h = seconds // 3600
            m = (seconds % 3600) // 60
            return f"{h}h {m}m"
        else:
            d = seconds // 86400
            h = (seconds % 86400) // 3600
            return f"{d}d {h}h"

    # --- Claim Operations ---

    # Microsecond-precision UTC text (timeutil.to_db): short expiry
    # comparisons don't collapse to a second, and the layout compares
    # lexically in the same order as the datetimes.
    @classmethod
    def _fmt_ts(cls, dt: datetime) -> str:
        """``dt`` as stored: UTC (#63)."""
        return timeutil.to_db(dt)

    def _load_pending_requests(self, claim: Claim) -> None:
        rows = self.db.execute(
            """
            SELECT * FROM claim_requests
            WHERE claim_id = ? AND acknowledged = 0
            ORDER BY requested_at ASC
            """,
            (claim.id,),
        )
        claim.pending_requests = [ClaimRequest.from_row(r) for r in rows]

    def _require_sbc_id(self, sbc_name: str) -> int:
        sbc = self.get_sbc_by_name(sbc_name)
        if sbc is None:
            raise UnknownSBCError(f"SBC '{sbc_name}' does not exist")
        return sbc.id

    def sweep_claims(
        self,
        grace_seconds: int,
        prune_after_days: int,
        activity_retention_days: int = ACTIVITY_RETENTION_DAYS,
    ) -> dict:
        """One claim sweep, shared by ``labctl claims expire`` and the MCP
        server's sweep thread: release expired and dead-session claims,
        prune released claims and old activity. Returns the counts."""
        return {
            "expired": self.expire_stale_claims(grace_seconds=grace_seconds),
            "dead": self.release_dead_sessions(grace_seconds=grace_seconds),
            "pruned": self.prune_released_claims(older_than_days=prune_after_days),
            "activity_pruned": self.prune_activity_events(
                older_than_days=activity_retention_days
            ),
        }

    def expire_stale_claims(self, grace_seconds: int = 60) -> int:
        """Mark claims past their deadline (+ grace) as released.

        Returns the number of claims released by this sweep. Safe to call
        repeatedly; only unreleased rows with an elapsed deadline are touched.
        """
        cutoff = self._fmt_ts(timeutil.now() - timedelta(seconds=grace_seconds))
        with self.db.connect() as conn:
            self._begin_write(conn)
            expired = self._release_expired(conn, cutoff)
        self._record_expired(expired)
        return len(expired)

    @staticmethod
    def _begin_write(conn) -> None:
        """Start ``conn``'s transaction with the write lock (BEGIN
        IMMEDIATE), so what it reads stays true until it commits. Call it
        first: a transaction already open (Python's implicit deferred
        BEGIN) would not hold the lock, so that is refused."""
        if conn.in_transaction:
            raise RuntimeError("_begin_write must start the transaction")
        conn.execute("BEGIN IMMEDIATE")

    @staticmethod
    def _release_expired(conn, cutoff: str, holder: Optional[tuple] = None) -> list:
        """Release unreleased claims whose deadline is before ``cutoff``,
        in a transaction begun with _begin_write; return them (id, sbc_id,
        agent_name, sbc_name) for _record_expired. ``holder`` =
        (sbc_id, session_id, owner) limits it to that holder's claim on
        that SBC. Under the write lock nothing changes between the SELECT
        and the UPDATE, so each expiry is released, and recorded, once.
        """
        if not conn.in_transaction:
            raise RuntimeError("_release_expired needs _begin_write first")
        where = "c.released_at IS NULL AND c.expires_at < ?"
        params: list = [cutoff]
        if holder is not None:
            sbc_id, session_id, owner = holder
            where += (
                " AND c.sbc_id = ?"
                " AND (c.session_id = ? OR (c.owner IS NOT NULL AND c.owner = ?))"
            )
            params += [sbc_id, session_id, owner]
        expired = conn.execute(
            "SELECT c.id, c.sbc_id, c.agent_name, s.name AS sbc_name"
            f" FROM claims c JOIN sbcs s ON s.id = c.sbc_id WHERE {where}",
            params,
        ).fetchall()
        if expired:
            ids = [row["id"] for row in expired]
            # Microseconds (not CURRENT_TIMESTAMP's seconds), so the end of a
            # claim and an action in the same second order correctly (#84).
            conn.execute(
                f"""
                UPDATE claims
                SET released_at = ?,
                    release_reason = ?,
                    released_by = 'system'
                WHERE released_at IS NULL AND id IN ({", ".join("?" * len(ids))})
                """,
                (
                    ResourceManager._fmt_ts(timeutil.now()),
                    ReleaseReason.EXPIRED.value,
                    *ids,
                ),
            )
        return expired

    def _record_expired(self, expired: list, message: Optional[str] = None) -> None:
        """One claim_expired event per released claim. The claim ran out:
        whoever's call swept it didn't release it, so it is the system's.

        The claim's ID goes in the details, not audit_log.claim_id: that
        column references claims(id) with no ON DELETE, so filling it
        would stop the claim (and its SBC) from ever being deleted.
        """
        for row in expired:
            with audit.activity_context("system", "internal"):
                audit.emit(
                    self.db,
                    action="claim_expired",
                    entity_type="sbc",
                    entity_id=row["sbc_id"],
                    entity_name=row["sbc_name"],
                    details={
                        "message": message or f"Claim by {row['agent_name']} expired",
                        "claim": row["id"],
                    },
                )

    @staticmethod
    def _is_pid_alive(pid: int) -> bool:
        """Check whether a process is alive (works on Linux/macOS)."""
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            # Process exists but we can't signal it — still alive.
            return True
        except OSError:
            return False

    @staticmethod
    def _process_start_epoch(pid: int) -> Optional[float]:
        """Wall-clock start time of ``pid`` from /proc, or None if unknown.

        Linux only: start = boot time (``btime`` in /proc/stat) + the
        process's ``starttime`` (field 22 of /proc/<pid>/stat, in clock
        ticks). Returns None on other platforms or any read/parse failure.
        """
        try:
            with open(f"/proc/{pid}/stat") as f:
                stat = f.read()
            # comm (field 2) is parenthesised and may contain spaces or ")",
            # so split after the last ")": the rest starts at field 3.
            start_ticks = int(stat.rsplit(")", 1)[1].split()[19])
            with open("/proc/stat") as f:
                btime = next(
                    int(line.split()[1]) for line in f if line.startswith("btime ")
                )
            return btime + start_ticks / os.sysconf("SC_CLK_TCK")
        except (OSError, ValueError, IndexError, StopIteration):
            return None

    # Slack for comparing a process start time with a session epoch: both are
    # derived from the wall clock (btime shifts with clock steps) and rounded.
    _SESSION_START_SLACK_SECONDS = 2.0

    def _is_session_alive(self, pid: int, epoch: Optional[int]) -> bool:
        """True if ``pid`` is still the process that created the session.

        An mcp-stdio session ID is ``mcp-stdio:<pid>-<epoch>``, where the
        server records ``epoch`` shortly *after* it starts. So the original
        process started at or before ``epoch``, while a process that reuses
        the PID started after the original exited. When the start time
        can't be read, fall back to the PID check alone.
        """
        if not self._is_pid_alive(pid):
            return False
        if epoch is None:
            return True
        started = self._process_start_epoch(pid)
        if started is None:
            return True
        return started <= epoch + self._SESSION_START_SLACK_SECONDS

    @staticmethod
    def session_process(session_id: str) -> Optional[tuple[int, Optional[int]]]:
        """The (pid, epoch) in an MCP session ID,
        ``mcp-<transport>:<pid>-<epoch>`` (over authenticated HTTP followed
        by ``:<username>``); epoch None for old IDs without one, and None
        for any other session ID."""
        try:
            payload = session_id.split(":", 1)[1]
            pid_part, _, epoch_part = payload.partition("-")
            pid = int(pid_part)
        except (IndexError, ValueError):
            return None
        try:
            return pid, int(epoch_part.split(":", 1)[0])
        except ValueError:
            return pid, None

    def session_server_gone(self, session_id: str) -> bool:
        """True if the MCP server process of ``session_id`` has exited, as
        far as this host can see (a process in another PID namespace looks
        gone); False for a session ID that names no process."""
        process = self.session_process(session_id)
        return process is not None and not self._is_session_alive(*process)

    def release_dead_sessions(self, grace_seconds: int = 60) -> int:
        """Release claims whose MCP server process has exited.

        Parses ``mcp-stdio:<pid>-<epoch>`` and ``mcp-http:<pid>-<epoch>``
        session IDs (HTTP ones may end in ``:<username>``). If the session's
        process is gone (dead PID, or the PID now belongs to a newer
        process — see ``_is_session_alive``) **and** the claim's deadline +
        grace has passed, the claim is released as ``session-lost``. Claims
        with other ``session_kind`` values (cli, web) are skipped.

        Session claims (#73) are no exception: a process that looks gone
        may only be out of sight (another PID namespace, e.g. a container
        sharing the database), so a claim still inside its deadline is
        kept. A session claim's deadline is its heartbeat window, so a
        really dead session's claim goes within that window.
        """
        rows = self.db.execute("""
            SELECT c.*, s.name AS sbc_name
            FROM claims c JOIN sbcs s ON s.id = c.sbc_id
            WHERE c.released_at IS NULL
              AND c.session_kind IN ('mcp-stdio', 'mcp-http')
            """)
        released = 0
        cutoff = timeutil.now() - timedelta(seconds=grace_seconds)
        for row in rows:
            claim = Claim.from_row(row)
            process = self.session_process(claim.session_id)
            if process is None or self._is_session_alive(*process):
                continue
            pid = process[0]

            # PID is dead — but only release if past grace
            if claim.expires_at and claim.expires_at > cutoff:
                continue

            if not self.db.execute_modify(
                """
                UPDATE claims
                SET released_at = ?,
                    release_reason = ?,
                    released_by = 'system'
                WHERE id = ? AND released_at IS NULL
                """,
                (
                    self._fmt_ts(timeutil.now()),
                    ReleaseReason.SESSION_LOST.value,
                    claim.id,
                ),
            ):
                continue  # released meanwhile (another sweep, its holder)
            logger.info(
                "Released claim on '%s' (dead session pid=%d, agent=%s)",
                claim.sbc_name,
                pid,
                claim.agent_name,
            )
            self._audit_log(
                "session_lost",
                "sbc",
                claim.sbc_id,
                claim.sbc_name,
                f"Session pid={pid} died, claim released "
                f"(was held by {claim.agent_name})",
            )
            released += 1
        return released

    def end_session_claims(self, session_id: str) -> list[Claim]:
        """End the open claims of ``session_id`` as ``session-lost``.

        For an MCP server that is exiting: its session ends without the
        holder having released its claims, so they end as
        :meth:`release_dead_sessions` ends a dead process's claims: no
        release statement (#84 §2: the next claimant is told the state is
        unknown), ``released_by`` ``system``, and one ``session_lost``
        event each, recorded under the current audit actor. The session's
        per-user sessions (``<session_id>:<user>``, authenticated HTTP)
        are included. A claim already past its deadline is left for the
        sweep: it expired, and is recorded so.

        Returns the claims ended, as stored now.
        """
        now = timeutil.now()
        ended_at = self._fmt_ts(now)  # microseconds (#84)
        with self.db.connect() as conn:
            self._begin_write(conn)
            rows = conn.execute(
                """
                SELECT c.id, c.sbc_id, c.agent_name, s.name AS sbc_name
                FROM claims c JOIN sbcs s ON s.id = c.sbc_id
                WHERE c.released_at IS NULL
                  AND c.expires_at >= ?
                  AND (c.session_id = ?
                       OR substr(c.session_id, 1, length(?) + 1) = ? || ':')
                """,
                (ended_at, session_id, session_id, session_id),
            ).fetchall()
            ended = []
            for row in rows:
                cursor = conn.execute(
                    """
                    UPDATE claims
                    SET released_at = ?,
                        release_reason = ?,
                        released_by = 'system'
                    WHERE id = ? AND released_at IS NULL
                    """,
                    (ended_at, ReleaseReason.SESSION_LOST.value, row["id"]),
                )
                if cursor.rowcount:
                    ended.append(row)
        for row in ended:
            logger.info(
                "Released claim on '%s' (session %s ended)",
                row["sbc_name"],
                session_id,
            )
            self._audit_log(
                "session_lost",
                "sbc",
                row["sbc_id"],
                row["sbc_name"],
                f"Session {session_id} ended, claim released "
                f"(was held by {row['agent_name']})",
            )
        return [self._get_claim_by_id(row["id"]) for row in ended]

    def prune_released_claims(self, older_than_days: int = 30) -> int:
        """Delete released claim rows older than the retention threshold.

        Only rows with a non-NULL ``released_at`` are eligible. Active
        (unreleased) claims are never pruned.
        """
        cutoff = self._fmt_ts(timeutil.now() - timedelta(days=older_than_days))
        count = self.db.execute_modify(
            """
            DELETE FROM claims
            WHERE released_at IS NOT NULL AND released_at < ?
            """,
            (cutoff,),
        )
        if count:
            logger.info(
                "Pruned %d released claims older than %d days", count, older_than_days
            )
        return count

    def prune_activity_events(
        self, older_than_days: int = ACTIVITY_RETENTION_DAYS
    ) -> int:
        """Delete audit events older than the retention threshold."""
        count = audit.prune_old_events(self.db, older_than_days=older_than_days)
        if count:
            logger.info(
                "Pruned %d activity events older than %d days",
                count,
                older_than_days,
            )
        return count

    def get_claim_metrics(self) -> dict:
        """Aggregate statistics across all claims (active and released)."""
        rows = self.db.execute("""
            SELECT
                COUNT(*)                                        AS total,
                SUM(CASE WHEN released_at IS NULL THEN 1 ELSE 0 END) AS active,
                SUM(CASE WHEN release_reason = 'released'       THEN 1 ELSE 0 END) AS released,
                SUM(CASE WHEN release_reason = 'expired'        THEN 1 ELSE 0 END) AS expired,
                SUM(CASE WHEN release_reason = 'force-released' THEN 1 ELSE 0 END) AS force_released,
                SUM(CASE WHEN release_reason = 'session-lost'   THEN 1 ELSE 0 END) AS session_lost,
                AVG(CASE WHEN released_at IS NOT NULL
                    THEN CAST(
                        (julianday(released_at) - julianday(acquired_at))
                        * 86400 AS INTEGER)
                    ELSE NULL END)                              AS avg_duration_seconds
            FROM claims
            """)  # noqa: E501
        row = rows[0] if rows else None
        if not row:
            return {
                "total": 0,
                "active": 0,
                "released": 0,
                "expired": 0,
                "force_released": 0,
                "session_lost": 0,
                "avg_duration_seconds": None,
            }
        return {
            "total": row["total"] or 0,
            "active": row["active"] or 0,
            "released": row["released"] or 0,
            "expired": row["expired"] or 0,
            "force_released": row["force_released"] or 0,
            "session_lost": row["session_lost"] or 0,
            "avg_duration_seconds": (
                round(row["avg_duration_seconds"])
                if row["avg_duration_seconds"] is not None
                else None
            ),
        }

    def claim_sbc(
        self,
        sbc_name: str,
        agent_name: str,
        session_id: str,
        session_kind: str,
        duration_seconds: int,
        reason: str,
        context: Optional[dict] = None,
        grace_seconds: int = 60,
        owner: Optional[str] = None,
        hold: str = ClaimHold.FIXED.value,
        custody_id: Optional[str] = None,
        *,
        default_custody_id: Optional[str] = None,
        acknowledge_nonfunctional: bool = False,
    ) -> Claim:
        """Acquire an exclusive claim on an SBC.

        ``owner`` is the authenticated labctl username, if any (see
        :class:`ClaimActor`). ``hold`` is a :class:`ClaimHold` value; for
        a session claim, ``duration_seconds`` is its heartbeat window.

        Custody identity (#84 §1). It is used by custody
        (:meth:`get_custody`) only. It grants no claim rights, and no claim
        check reads it. It is chosen in this order:

        1. ``custody_id``: what the caller supplied. It is checked first,
           before anything is claimed (InvalidCustodyIdError): at most
           CUSTODY_ID_MAX_CHARS, no refused characters. Blank counts as
           not given.
        2. ``default_custody_id``: the identity the surface derives for its
           caller, such as the MCP server's
           ``<session_id>#<mcp-session-id>``. Surfaces should always pass
           it. It is normalized (:func:`normalize_custody_key`), never
           refused: it has no length limit, and a refused character is
           stored escaped. Blank counts as not given.
        3. Otherwise the core's fallback (:meth:`_default_custody_id`), for
           direct callers. It is normalized the same way.

        Only a ``custody_id`` the caller supplied can refuse the claim.

        Runs an expire-stale sweep inside the acquisition transaction so
        the partial unique index can't block a legitimate caller behind a
        claim whose deadline has already passed.

        Refuses (via ChannelBusyError) if any actuator channel referenced
        by this SBC's bindings is currently held by an in-flight verb.
        Snapshot check only; ownership across the claim's lifetime is
        enforced by the DB-backed claim row.

        Acknowledgement (#84 §7, Phase 2). On a board with
        ``custody_ack_required`` on, whose last release statement
        (:meth:`_last_statement`) said ``functional: no``, the claim needs
        ``acknowledge_nonfunctional=True``; without it,
        :class:`NonfunctionalUnacknowledgedError` carries that release and
        nothing is claimed. The setting and the statement are read inside
        the claim's write transaction, after the conflict check and before
        the INSERT, so a release or a settings edit (both need the write
        lock) can't land between the check and the claim. A refusal rolls
        the transaction back, this call's sweep of expired claims
        included: nothing it swept is released or recorded (the next sweep
        does it). The caller records the refusal (record_claim_refusal,
        ``nonfunctional_unacknowledged``): only it knows what was
        attempted.

        - It applies wherever a claim row would be inserted, so to a
          holder replacing its own expired claim too, and to the holder
          that released ``no`` itself. A caller that finds its own active
          claim gets ClaimConflict as before, never this.
        - A claim that ended without a statement (expired, session lost,
          force-released) neither sets nor clears the condition; a later
          statement other than ``no`` (a plain release stores ``unknown``)
          clears it.
        - Acknowledged when needed: the ``claim`` activity row's details
          carry ``acknowledged_nonfunctional`` and ``released_claim``, and
          the returned Claim's ``acknowledged_release`` is that claim's id.
          Passed when not needed (the setting off, or no ``no`` statement):
          ignored, nothing recorded, so with the setting off a claim is
          exactly what it was before Phase 2.
        - If reading the setting or the statement fails, the claim fails
          with that database error like any failure inside the INSERT's
          transaction: fail closed, no claim, and no claim refusal.

        Raises:
            TypeError: ``acknowledge_nonfunctional`` is not a bool
                (checked first; nothing is claimed).
            InvalidCustodyIdError: ``custody_id`` is refused (see above).
            InvalidClaimTextError: ``reason`` or ``agent_name`` has no
                UTF-8 form.
            UnknownSBCError: No such board.
            ClaimConflict: The board is claimed (the caller's own claim
                included); checked before the acknowledgement.
            NonfunctionalUnacknowledgedError: The acknowledgement is
                needed and was not given.
        """
        if not isinstance(acknowledge_nonfunctional, bool):
            raise TypeError(
                "acknowledge_nonfunctional must be a bool, not "
                f"{type(acknowledge_nonfunctional).__name__}"
            )
        custody_id = validate_custody_id(custody_id)
        check_claim_text(reason=reason, agent_name=agent_name)
        if custody_id is None and default_custody_id is not None:
            custody_id = normalize_custody_key(default_custody_id) or None
        if custody_id is None:
            custody_id = self._default_custody_id(session_id, session_kind, owner)
        sbc_id = self._require_sbc_id(sbc_name)

        # Phase 6 gate: no actuator-channel verb in flight on bound channels.
        # Imported lazily to avoid cycles and to keep the manager core
        # decoupled from the actuators package at import time.
        from labctl.actuators.runtime import check_no_channel_busy_for_sbc

        check_no_channel_busy_for_sbc(self, sbc_id)
        context_json = json.dumps(context) if context else None
        cutoff = self._fmt_ts(timeutil.now() - timedelta(seconds=grace_seconds))

        with self.db.connect() as conn:
            # Release expired claims (on any SBC) within the same
            # transaction so the UNIQUE index reflects current reality.
            self._begin_write(conn)
            swept = self._release_expired(conn, cutoff)
            # The grace period protects an expired claim from others, not
            # from its own holder: re-claiming replaces it straight away.
            replaced = self._release_expired(
                conn,
                self._fmt_ts(timeutil.now()),
                holder=(sbc_id, session_id, owner),
            )

            # Check for active claim after the sweep
            cursor = conn.execute(
                """
                SELECT c.*, s.name AS sbc_name
                FROM claims c
                JOIN sbcs s ON s.id = c.sbc_id
                WHERE c.sbc_id = ? AND c.released_at IS NULL
                """,
                (sbc_id,),
            )
            existing = cursor.fetchone()
            if existing is not None:
                raise ClaimConflict(Claim.from_row(existing))

            # #84 §7: under the same write lock as the INSERT below. Raising
            # rolls back the whole transaction, the sweeps above included.
            to_acknowledge = self._release_to_acknowledge(conn, sbc_id)
            if to_acknowledge is not None and not acknowledge_nonfunctional:
                raise NonfunctionalUnacknowledgedError(sbc_name, to_acknowledge)

            now = timeutil.now()
            expires_at = now + timedelta(seconds=duration_seconds)
            cursor = conn.execute(
                """
                INSERT INTO claims (
                    sbc_id, agent_name, session_id, session_kind, owner, hold,
                    reason, context_json, acquired_at, duration_seconds,
                    last_activity, expires_at, custody_id
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    sbc_id,
                    agent_name,
                    session_id,
                    session_kind,
                    owner or None,
                    ClaimHold(hold).value,
                    reason,
                    context_json,
                    self._fmt_ts(now),
                    duration_seconds,
                    self._fmt_ts(now),
                    self._fmt_ts(expires_at),
                    custody_id,
                ),
            )
            claim_id = cursor.lastrowid
            cursor = conn.execute(
                """
                SELECT c.*, s.name AS sbc_name
                FROM claims c JOIN sbcs s ON s.id = c.sbc_id
                WHERE c.id = ?
                """,
                (claim_id,),
            )
            claim = Claim.from_row(cursor.fetchone())

        self._record_expired(swept)
        self._record_expired(
            replaced, "Expired claim replaced by its holder's new claim"
        )
        held_for = (
            "for its session" if claim.session_held else f"for {duration_seconds}s"
        )
        message = f"Claimed by {agent_name} ({session_kind}) {held_for}: {reason}"
        if to_acknowledge is None:
            self._audit_log("claim", "sbc", sbc_id, sbc_name, message)
            return claim
        claim.acknowledged_release = to_acknowledge.claim_id
        audit.emit(
            self.db,
            action="claim",
            entity_type="sbc",
            entity_id=sbc_id,
            entity_name=sbc_name,
            details={
                "message": (
                    f"{message}; acknowledged the last release as not "
                    f"functional ({to_acknowledge.text()})"
                ),
                "acknowledged_nonfunctional": True,
                "released_claim": to_acknowledge.claim_id,
            },
        )
        return claim

    @staticmethod
    def _last_statement(conn, sbc_id: int) -> Optional[sqlite3.Row]:
        """The board's last release statement (#84 §2, §7): its most
        recent claim that ended with one (``release_reason`` ``released``,
        highest claim id), or None. The claim Phase 1's
        ``last_fingerprint`` comes from (_board_claims), so a claim that
        expired, lost its session or was force-released is skipped: it
        says nothing about the board.

        One query, on idx_claims_sbc_latest, through ``conn`` so the claim
        gate reads it inside its write transaction. The acknowledgement
        gate (:meth:`_release_to_acknowledge`) and the web detail page
        (:meth:`last_nonfunctional_release`) both use it."""
        return conn.execute(
            "SELECT id, agent_name, custody_id, released_at,"
            " release_functional, release_functional_state"
            " FROM claims WHERE sbc_id = ? AND release_reason = ?"
            " ORDER BY id DESC LIMIT 1",
            (sbc_id, ReleaseReason.RELEASED.value),
        ).fetchone()

    @staticmethod
    def _nonfunctional(row: Optional[sqlite3.Row]) -> Optional[NonfunctionalRelease]:
        """``row`` (from _last_statement) when it said ``functional: no``.
        A row released before v16 has no ``functional``: unknown."""
        if row is None or row["release_functional"] != Functional.NO.value:
            return None
        return NonfunctionalRelease(
            claim_id=row["id"],
            agent_name=row["agent_name"],
            custody_id=row["custody_id"],
            released_at=timeutil.from_db(row["released_at"]),
            functional_state=row["release_functional_state"],
        )

    def _release_to_acknowledge(
        self, conn, sbc_id: int
    ) -> Optional[NonfunctionalRelease]:
        """The release a claim on the board must acknowledge (#84 §7):
        the last release statement, when the board's
        ``custody_ack_required`` is on and that statement said
        ``functional: no``; else None. With the setting off the statement
        isn't read at all. Errors propagate (claim_sbc fails closed)."""
        row = conn.execute(
            "SELECT custody_ack_required FROM sbcs WHERE id = ?", (sbc_id,)
        ).fetchone()
        if row is None or not row["custody_ack_required"]:
            return None
        return self._nonfunctional(self._last_statement(conn, sbc_id))

    def last_nonfunctional_release(
        self, sbc_name: str
    ) -> Optional[NonfunctionalRelease]:
        """The board's last release statement when it said ``functional:
        no`` (whatever ``custody_ack_required`` says), else None: what the
        web detail page shows (#84 §7). The same statement the claim gate
        reads (:meth:`_last_statement`).

        Raises:
            UnknownSBCError: No such board.
        """
        with self.db.snapshot() as conn:
            row = conn.execute(
                "SELECT id FROM sbcs WHERE name = ?", (sbc_name,)
            ).fetchone()
            if row is None:
                raise UnknownSBCError(f"SBC '{sbc_name}' does not exist")
            return self._nonfunctional(self._last_statement(conn, row["id"]))

    def custody_status(
        self, sbc_name: Optional[str] = None, *, now: Optional[datetime] = None
    ) -> dict[str, CustodyStatus]:
        """Each board's custody badges (#87), by board name: ``sbc_name``'s
        only when given (an unknown name gives {}), else every board's.

        A light lookup for the dashboard, three queries for all the boards
        (no :meth:`get_custody` per board), from the definitions custody
        already has:

        - ``warning`` and ``no_statement``: the board's most recent ended
          claim (:func:`claim_end`, so a claim past its deadline that no
          sweep has reached counts), told by :func:`warning_text` with no
          caller identity: the warning a full custody block without one
          has; ``no_statement`` when that claim ended without a statement.
          Claims on a board are exclusive, so that claim is one of its
          last two (only the newest can still hold it).
        - ``not_functional``: the board's last release statement (as
          :meth:`_last_statement` reads it) said ``functional: no``.
        - ``ack_required`` and ``ack_pending``: the board's
          ``custody_ack_required``, and whether ``not_functional`` holds
          with it on: the claim gate's condition (D018 decision 7).

        ``now`` (default: the current time) decides which claims have run
        out; a caller that also reads :meth:`get_custody` passes both the
        same ``now``, so a claim reaching its deadline in between is ended
        in both or neither.
        """
        where, params = ("WHERE s.name = ?", (sbc_name,)) if sbc_name else ("", ())
        with self.db.snapshot() as conn:
            if now is None:
                now = timeutil.now()
            boards = conn.execute(
                f"SELECT s.id, s.name, s.custody_ack_required FROM sbcs s {where}",
                params,
            ).fetchall()
            recent = conn.execute(
                "SELECT c.*, s.name AS sbc_name FROM sbcs s"
                " JOIN claims c ON c.sbc_id = s.id AND c.id IN"
                " (SELECT id FROM claims WHERE sbc_id = s.id"
                f" ORDER BY id DESC LIMIT 2) {where}",
                params,
            ).fetchall()
            statements = conn.execute(
                "SELECT c.sbc_id, c.id, c.agent_name, c.custody_id,"
                " c.released_at, c.release_functional,"
                " c.release_functional_state FROM sbcs s"
                " JOIN claims c ON c.id ="
                " (SELECT id FROM claims WHERE sbc_id = s.id"
                f" AND release_reason = ? ORDER BY id DESC LIMIT 1) {where}",
                (ReleaseReason.RELEASED.value, *params),
            ).fetchall()
        last_ended: dict[int, tuple[Claim, datetime]] = {}
        for row in recent:
            claim = Claim.from_row(row)
            end = claim_end(claim, now)
            known = last_ended.get(claim.sbc_id)
            if end is not None and (known is None or claim.id > known[0].id):
                last_ended[claim.sbc_id] = (claim, end)
        broken = {
            row["sbc_id"]: self._nonfunctional(row) is not None for row in statements
        }
        found = {}
        for board in boards:
            claim, end = last_ended.get(board["id"], (None, None))
            warning = warning_text(claim, end, FULL_CAPS)
            not_functional = broken.get(board["id"], False)
            ack_required = bool(board["custody_ack_required"])
            found[board["name"]] = CustodyStatus(
                warning=warning,
                not_functional=not_functional,
                no_statement=warning is not None and not claim.has_statement,
                ack_required=ack_required,
                ack_pending=ack_required and not_functional,
            )
        return found

    @staticmethod
    def _default_custody_id(
        session_id: str, session_kind: str, owner: Optional[str]
    ) -> str:
        """The custody identity of a claim made with neither a custody_id
        nor a default_custody_id (#84 §1). The last resort.

        Surfaces should pass ``default_custody_id`` instead, so that the
        identity doesn't depend on ambient state. This fallback is for
        direct callers, and for a surface that can't derive one.

        - MCP claims get their session ID. Over MCP HTTP that ID is per
          server process and user (D015), so two connections under one API
          key share it. #84 wants them to be different holders, so the MCP
          surface passes ``default_custody_id=f"{session_id}#<mcp-session-
          id>"``.
        - Other claims get the activity-log actor of the calling front end
          (``cli:<user>``, ``api:<user>``), read from the audit context.
        - With no front end's actor set (a direct call), the identity is
          worked out from the claim (:func:`derived_custody_id`). For CLI
          and REST claims that is the same as the actor.

        The result is normalized (:func:`normalize_custody_key`).
        """
        if session_kind in (SessionKind.MCP_STDIO.value, SessionKind.MCP_HTTP.value):
            return normalize_custody_key(session_id)
        actor = audit.current_actor()
        # "internal"/"system": no front end set the actor (a direct call, a
        # test); fall back to the identity the claim itself implies.
        if actor and actor not in ("internal", "system"):
            return normalize_custody_key(actor)
        return derived_custody_id(session_id, session_kind, owner)

    def get_active_claim(self, sbc_name: str) -> Optional[Claim]:
        """Return the active claim on an SBC, or None if free."""
        claim = self.get_open_claim(sbc_name)
        # If materialized deadline passed, treat as free — the next sweep
        # will commit the release. Don't return a zombie as active.
        if claim is None or not claim.is_active:
            return None
        self._load_pending_requests(claim)
        return claim

    def get_open_claim(self, sbc_name: str) -> Optional[Claim]:
        """The unreleased claim on an SBC, including one past its deadline
        that hasn't been swept yet, or None."""
        sbc_id = self._require_sbc_id(sbc_name)
        row = self.db.execute_one(
            """
            SELECT c.*, s.name AS sbc_name
            FROM claims c JOIN sbcs s ON s.id = c.sbc_id
            WHERE c.sbc_id = ? AND c.released_at IS NULL
            """,
            (sbc_id,),
        )
        return Claim.from_row(row) if row else None

    def list_active_claims(self) -> list[Claim]:
        """All currently active claims across the lab."""
        rows = self.db.execute("""
            SELECT c.*, s.name AS sbc_name
            FROM claims c JOIN sbcs s ON s.id = c.sbc_id
            WHERE c.released_at IS NULL
            ORDER BY c.acquired_at ASC
            """)
        claims = []
        for row in rows:
            claim = Claim.from_row(row)
            if claim.is_active:
                self._load_pending_requests(claim)
                claims.append(claim)
        return claims

    def list_claim_history(self, sbc_name: str, limit: int = 10) -> list[Claim]:
        """Past (released) claims for a specific SBC, newest first."""
        sbc_id = self._require_sbc_id(sbc_name)
        rows = self.db.execute(
            """
            SELECT c.*, s.name AS sbc_name
            FROM claims c JOIN sbcs s ON s.id = c.sbc_id
            WHERE c.sbc_id = ? AND c.released_at IS NOT NULL
            ORDER BY c.released_at DESC, c.id DESC
            LIMIT ?
            """,
            (sbc_id, limit),
        )
        return [Claim.from_row(r) for r in rows]

    def release_claim(
        self,
        sbc_name: str,
        session_id: str,
        owner: Optional[str] = None,
        released_by: Optional[str] = None,
        statement: Optional[ReleaseStatement] = None,
    ) -> Claim:
        """Release the active claim held by ``session_id`` (or by the
        authenticated user ``owner``, from any session) on an SBC.

        Args:
            sbc_name: The board.
            session_id: The caller's claim session.
            owner: The caller's authenticated username, if any.
            released_by: Who released it (default: the claim's agent name).
            statement: What the holder says about the board it leaves
                (#84 §2), as a ReleaseStatement. None means functional
                ``unknown`` and no text, as an older client's plain
                release is.

        Returns:
            The claim as stored now: released, with the statement and the
            state labctl last recorded for the board (``release_observed``,
            see :meth:`observed_state`; nothing is probed), all written in
            the one UPDATE that releases it. The claim is checked, the
            state read and the UPDATE made in one write transaction, so
            the observed state is the board's as of the release: no action
            recorded meanwhile is missing from it.

        Raises:
            ClaimNotFoundError: no active claim (or it ended meanwhile).
            NotClaimantError: someone else holds it.
            TypeError: ``statement`` is not a ReleaseStatement (a dict,
                say); nothing is released. Build one: its constructor
                checks the limits.
            InvalidReleaseStatementError: ``statement`` was changed after
                it was built and is no longer valid; nothing is released.
        """
        if statement is not None and not isinstance(statement, ReleaseStatement):
            raise TypeError(
                "statement must be a ReleaseStatement or None, not "
                f"{type(statement).__name__}"
            )
        # Check it again: a ReleaseStatement is checked when built, but its
        # fingerprint dict could have been changed since.
        statement = replace(statement) if statement is not None else ReleaseStatement()
        with self.db.write_transaction():
            claim = self._release_checked(sbc_name, session_id, owner)
            sbc = self.get_sbc(claim.sbc_id)
            observed = (
                self.observed_state(sbc, since=claim.acquired_at) if sbc else None
            )
            self._store_release(claim, statement, observed, released_by)
        self._audit_log(
            "release",
            "sbc",
            claim.sbc_id,
            sbc_name,
            f"Released by {released_by or claim.agent_name}",
        )
        # Re-fetch fresh state so callers see released_at populated.
        return self._get_claim_by_id(claim.id)

    def _release_checked(
        self, sbc_name: str, session_id: str, owner: Optional[str]
    ) -> Claim:
        """The active claim on ``sbc_name``, if the caller holds it."""
        claim = self.get_active_claim(sbc_name)
        if claim is None:
            raise ClaimNotFoundError(f"No active claim on SBC '{sbc_name}'")
        if not ClaimActor(session_id, owner).holds(claim):
            raise NotClaimantError(
                f"Claim on '{sbc_name}' is held by a different session"
            )
        return claim

    def _store_release(
        self,
        claim: Claim,
        statement: ReleaseStatement,
        observed: Optional[dict],
        released_by: Optional[str],
    ) -> None:
        """Release ``claim`` with ``statement`` and ``observed``."""
        # Conditional on the claim still being open (belt and braces: the
        # caller's write transaction already holds the lock).
        released = self.db.execute_modify(
            """
            UPDATE claims
            SET released_at = ?,
                release_reason = ?,
                released_by = ?,
                release_summary = ?,
                release_functional_state = ?,
                release_functional = ?,
                release_fingerprint = ?,
                release_observed = ?
            WHERE id = ? AND released_at IS NULL
            """,
            (
                self._fmt_ts(timeutil.now()),
                ReleaseReason.RELEASED.value,
                released_by or claim.agent_name,
                statement.summary,
                statement.functional_state,
                statement.functional,
                (
                    fingerprint_json(statement.fingerprint)
                    if statement.fingerprint
                    else None
                ),
                json.dumps(observed, separators=(",", ":")) if observed else None,
                claim.id,
            ),
        )
        if not released:
            raise ClaimNotFoundError(f"No active claim on SBC '{claim.sbc_name}'")

    def record_change(
        self,
        sbc_name: str,
        session_id: str,
        category: Any,
        description: Any,
        revert_hint: Any = None,
        *,
        owner: Optional[str] = None,
    ) -> CustodyChange:
        """Declare a change the caller made to a board it holds (#84 §4).

        The change is stored under the caller's active claim, append-only,
        and lives as long as that claim (pruning the claim deletes it). It
        is shown under that holder in later custody blocks: in full by
        :meth:`get_custody` with ``full``, within the size cap in a
        claim's compact block.

        Whose claim: the caller's, by the rule :meth:`release_claim`
        follows (:class:`ClaimActor`): the same session, or the same
        authenticated user ``owner`` from any session (D013), so another
        MCP HTTP connection of that user may declare on the user's claim.
        Not by custody_id, which grants no claim rights (D016 decision
        2), and with no operator override: only the holder declares.

        Order and atomicity:

        1. The inputs are checked first (:class:`ChangeDeclaration`):
           nothing is read or written for a bad one, whatever the board.
        2. In one write transaction: the claim check, the per-claim cap,
           the INSERT and the heartbeat. A release or a sweep needs the
           write lock, so the claim can't end between the check and the
           INSERT. A claim past its deadline that no sweep has reached is
           not active, and is refused like no claim.
        3. The ``record_change`` activity row, after the commit (custody
           ignores it: CUSTODY_IGNORED_ACTIONS; the change itself is
           reported as the holder's).

        A refused call changes nothing, its claim's deadline included. A
        declaration is a call about the board by its claimant, so it
        heartbeats the claim (D015).

        Args:
            sbc_name: The board.
            session_id: The caller's claim session.
            category: One of :class:`ChangeCategory`'s values, exactly.
            description: What was changed (at most
                CHANGE_DESCRIPTION_MAX_BYTES as UTF-8; not blank).
            revert_hint: How to undo it (optional; at most
                CHANGE_REVERT_HINT_MAX_BYTES; blank is None).
            owner: The caller's authenticated username, if any.

        Returns:
            The stored change.

        Raises:
            InvalidCategoryError: an unknown category (it lists the valid
                ones); checked first.
            InvalidChangeError: description or revert_hint missing, of the
                wrong type, blank (description) or over its limit.
            UnknownSBCError: no such board.
            ClaimNotFoundError: no active claim on the board.
            NotClaimantError: someone else holds it.
            TooManyChangesError: the claim already has
                CHANGES_MAX_PER_CLAIM changes.
        """
        change = ChangeDeclaration(category, description, revert_hint)
        with self.db.write_transaction() as conn:
            claim = self._release_checked(sbc_name, session_id, owner)
            count = conn.execute(
                "SELECT COUNT(*) FROM custody_changes WHERE claim_id = ?",
                (claim.id,),
            ).fetchone()[0]
            if count >= CHANGES_MAX_PER_CLAIM:
                raise TooManyChangesError(sbc_name)
            cursor = conn.execute(
                """
                INSERT INTO custody_changes
                    (claim_id, category, description, revert_hint, actor,
                     recorded_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    claim.id,
                    change.category,
                    change.description,
                    change.revert_hint,
                    audit.current_actor(),
                    self._fmt_ts(timeutil.now()),
                ),
            )
            stored = CustodyChange.from_row(
                conn.execute(
                    "SELECT * FROM custody_changes WHERE id = ?", (cursor.lastrowid,)
                ).fetchone()
            )
            self.touch_claim(claim)
        summary = change.description
        if len(summary) > 80:
            summary = summary[:80] + "…"
        audit.emit(
            self.db,
            action="record_change",
            entity_type="sbc",
            entity_id=claim.sbc_id,
            entity_name=sbc_name,
            details={
                "message": f"{change.category} change declared: {summary}",
                "category": change.category,
                "change": stored.id,
                "claim": claim.id,
            },
        )
        return stored

    def _custody_changes(self, claim_ids: Sequence[int]) -> dict[int, list]:
        """The declared changes of ``claim_ids``, by claim id, each claim's
        in the order declared (on idx_custody_changes_claim). Claims
        without any are left out. Asked in chunks, under SQLite's limit on
        bound parameters (full custody may list thousands of holders)."""
        found: dict[int, list] = {}
        ids = sorted(set(claim_ids))
        for start in range(0, len(ids), 500):
            chunk = ids[start : start + 500]
            rows = self.db.execute(
                "SELECT * FROM custody_changes"
                f" WHERE claim_id IN ({', '.join('?' * len(chunk))})"
                " ORDER BY claim_id, id",
                tuple(chunk),
            )
            for row in rows:
                found.setdefault(row["claim_id"], []).append(
                    CustodyChange.from_row(row)
                )
        return found

    def force_release_claim(
        self, sbc_name: str, reason: str, released_by: str = "operator"
    ) -> Claim:
        """Operator override — forcibly release the active claim.

        Differs from :meth:`release_claim` in that no session-match check
        applies. The reason is appended to the audit log prominently.
        Raises InvalidClaimTextError for text with no UTF-8 form.
        """
        check_claim_text(reason=reason, agent_name=released_by)
        claim = self.get_active_claim(sbc_name)
        if claim is None:
            raise ClaimNotFoundError(f"No active claim on SBC '{sbc_name}'")
        if not self.db.execute_modify(
            """
            UPDATE claims
            SET released_at = ?,
                release_reason = ?,
                released_by = ?
            WHERE id = ? AND released_at IS NULL
            """,
            (
                self._fmt_ts(timeutil.now()),
                ReleaseReason.FORCE_RELEASED.value,
                released_by,
                claim.id,
            ),
        ):  # released meanwhile (its holder, a sweep): nothing to force
            raise ClaimNotFoundError(f"No active claim on SBC '{sbc_name}'")
        self._audit_log(
            "force_release",
            "sbc",
            claim.sbc_id,
            sbc_name,
            f"Force-released by {released_by} "
            f"(was held by {claim.agent_name}): {reason}",
        )
        return self._get_claim_by_id(claim.id)

    def renew_claim(
        self,
        sbc_name: str,
        session_id: str,
        duration_seconds: Optional[int] = None,
        owner: Optional[str] = None,
        hold: Optional[str] = None,
    ) -> Claim:
        """Extend an active claim's deadline (held by ``session_id`` or
        by the authenticated user ``owner``).

        If ``duration_seconds`` is omitted the previous duration is reused.
        ``last_activity`` and ``expires_at`` are both advanced to "now" and
        "now + duration_seconds" respectively.

        ``hold`` (a :class:`ClaimHold` value) switches how the claim is
        kept, and then needs the new hold's ``duration_seconds`` (for a
        session claim, its heartbeat window): keeping the old one could
        turn a 24 h fixed claim into a session claim that outlives a dead
        session by a day. Without ``hold``, a session claim keeps its
        window: renewing it is a heartbeat, and ``duration_seconds`` is
        ignored (it would turn into a fixed-length claim otherwise, #73).
        """
        claim = self.get_active_claim(sbc_name)
        if claim is None:
            raise ClaimNotFoundError(f"No active claim on SBC '{sbc_name}'")
        if not ClaimActor(session_id, owner).holds(claim):
            raise NotClaimantError(
                f"Claim on '{sbc_name}' is held by a different session"
            )
        new_hold = ClaimHold(hold).value if hold is not None else claim.hold
        if new_hold != claim.hold and duration_seconds is None:
            raise ValueError(
                f"switching a claim's hold to {new_hold!r} needs its duration "
                "(for a session claim, the heartbeat window)"
            )
        if duration_seconds is None or (hold is None and claim.session_held):
            new_duration = claim.duration_seconds
        else:
            new_duration = duration_seconds
        now = timeutil.now()
        new_expiry = now + timedelta(seconds=new_duration)
        updated = self.db.execute_modify(
            """
            UPDATE claims
            SET duration_seconds = ?,
                hold = ?,
                last_activity = ?,
                expires_at = ?,
                renewal_count = renewal_count + 1
            WHERE id = ? AND released_at IS NULL AND expires_at >= ?
            """,
            (
                new_duration,
                new_hold,
                self._fmt_ts(now),
                self._fmt_ts(new_expiry),
                claim.id,
                self._fmt_ts(now),
            ),
        )
        if not updated:  # released or expired meanwhile
            raise ClaimNotFoundError(f"No active claim on SBC '{sbc_name}'")
        audit.emit(
            self.db,
            action="claim_renew",
            entity_type="sbc",
            entity_id=claim.sbc_id,
            entity_name=sbc_name,
            details={
                "message": (
                    f"Claim by {claim.agent_name} renewed for its session"
                    if new_hold == ClaimHold.SESSION.value
                    else f"Claim by {claim.agent_name} renewed for {new_duration}s"
                ),
                "claim": claim.id,
            },
        )
        return self._get_claim_by_id(claim.id)

    def heartbeat_held_claim(
        self, sbc_name: str, actor: ClaimActor, claim_id: Optional[int] = None
    ) -> bool:
        """Heartbeat ``actor``'s active claim on ``sbc_name``; True if it
        still holds one (and it was heartbeated), False otherwise.

        One conditional UPDATE: the claim must be unreleased, not past its
        deadline, and held by ``actor`` (:meth:`ClaimActor.holds`), so a
        claim released or taken over meanwhile is never revived. The new
        deadline is computed from the row's own duration, so a renew to
        another duration is respected. With ``claim_id``, only that claim
        counts (not a later one by the same holder). Unknown SBCs raise
        UnknownSBCError.
        """
        sbc_id = self._require_sbc_id(sbc_name)
        now = self._fmt_ts(timeutil.now())
        changed = self.db.execute_modify(
            """
            UPDATE claims
            SET last_activity = ?,
                expires_at = strftime(
                    '%Y-%m-%d %H:%M:%f', ?, '+' || duration_seconds || ' seconds'
                ) || '000'
            WHERE sbc_id = ? AND released_at IS NULL AND expires_at >= ?
              AND (session_id = ? OR (COALESCE(?, '') != '' AND owner = ?))
              AND (? IS NULL OR id = ?)
            """,
            (
                now,
                now,
                sbc_id,
                now,
                actor.session_id,
                actor.owner,
                actor.owner,
                claim_id,
                claim_id,
            ),
        )
        return changed > 0

    def touch_claim(self, claim: Claim) -> bool:
        """Heartbeat an already-loaded active claim. Returns False when no
        row changed (released or past its deadline meanwhile)."""
        now = timeutil.now()
        new_expiry = now + timedelta(seconds=claim.duration_seconds)
        changed = self.db.execute_modify(
            """
            UPDATE claims
            SET last_activity = ?, expires_at = ?
            WHERE id = ? AND released_at IS NULL AND expires_at >= ?
            """,
            (self._fmt_ts(now), self._fmt_ts(new_expiry), claim.id, self._fmt_ts(now)),
        )
        return changed > 0

    def heartbeat_session_claims(self, actor: ClaimActor) -> int:
        """Heartbeat every session-held claim ``actor`` holds (#73): its
        deadline moves to now + its heartbeat window. Like
        :meth:`heartbeat_held_claim`, a claim already released or past its
        deadline is never revived. Returns how many were heartbeated.

        Every MCP tool call comes here, so it reads first: an UPDATE takes
        the database's write lock even when no row matches, and most
        callers hold no session claim."""
        now = self._fmt_ts(timeutil.now())
        holder = (
            "hold = ? AND released_at IS NULL AND expires_at >= ?"
            " AND (session_id = ? OR (COALESCE(?, '') != '' AND owner = ?))"
        )
        params = (
            ClaimHold.SESSION.value,
            now,
            actor.session_id,
            actor.owner,
            actor.owner,
        )
        if self.db.execute_one(f"SELECT 1 FROM claims WHERE {holder}", params) is None:
            return 0
        return self.db.execute_modify(
            f"""
            UPDATE claims
            SET last_activity = ?,
                expires_at = strftime(
                    '%Y-%m-%d %H:%M:%f', ?, '+' || duration_seconds || ' seconds'
                ) || '000'
            WHERE {holder}
            """,
            (now, now, *params),
        )

    def latest_claims_of(
        self, actor: ClaimActor, since: Optional[datetime] = None
    ) -> list[Claim]:
        """``actor``'s claims that are the latest claim on their board,
        active or not: what the actor holds, and the claims it held that
        nobody has claimed the board since (#73: a lapse is news to its
        holder until the board is claimed again). With ``since``, claims
        that ended before then (released, or past their deadline) are left
        out: the notices and require_claim refusals report a lapse only
        while it is news (LAPSE_NOTICE_SECONDS).

        Every MCP tool call asks this, so it starts from the actor's own
        claims (indexed by session and owner, schema v15), not from every
        board's latest claim."""
        params: list = [actor.session_id, actor.owner, actor.owner]
        released = ""
        if since is not None:
            released = " AND (c.released_at IS NULL OR c.released_at >= ?)"
            params.append(self._fmt_ts(since))
        rows = self.db.execute(
            f"""
            SELECT c.*, s.name AS sbc_name
            FROM claims c JOIN sbcs s ON s.id = c.sbc_id
            WHERE (c.session_id = ? OR (COALESCE(?, '') != '' AND c.owner = ?))
              {released}
              AND NOT EXISTS (
                  SELECT 1 FROM claims later
                  WHERE later.sbc_id = c.sbc_id AND later.id > c.id
              )
            ORDER BY s.name
            """,
            params,
        )
        claims = [Claim.from_row(r) for r in rows]
        if since is None:
            return claims
        # The notice window runs from when the lapse became known: its
        # release (a sweep that came late still makes it news), or its
        # deadline while no sweep has reached it. Not lapsed_at, which
        # dates an expired claim by its deadline however late the sweep.
        return [
            c for c in claims if c.is_active or (c.released_at or c.expires_at) >= since
        ]

    def lapsed_claim(
        self, sbc_name: str, actor: ClaimActor, since: Optional[datetime] = None
    ) -> Optional[Claim]:
        """``actor``'s claim on ``sbc_name`` that ended without them
        releasing it (expired, force-released, session lost), when nobody
        has claimed the board since (and, with ``since``, it ended no
        earlier); else None. The same lookup as the MCP notices
        (:meth:`latest_claims_of`), so the two never disagree."""
        self._require_sbc_id(sbc_name)  # UnknownSBCError for a typo
        for claim in self.latest_claims_of(actor, since=since):
            if claim.sbc_name == sbc_name and claim.lapsed:
                return claim
        return None

    def check_claim(
        self,
        sbc_name: str,
        actor: ClaimActor,
        *,
        override: bool = False,
        require_claim: bool = False,
        include_shared: bool = True,
        heartbeat: bool = True,
    ) -> Optional[Claim]:
        """Gate an operation that changes ``sbc_name`` on its claim (D013).

        Returns the active claim (or None) when ``actor`` may proceed:
        no claim (unless ``require_claim``), the actor's own claim (which
        is heartbeated), or an operator's explicit ``override`` (recorded
        in the activity log). Raises :class:`ClaimConflict` when someone
        else holds the claim, :class:`NotOperatorError` when an agent asks
        to override, and :class:`ClaimRequiredError` when ``require_claim``
        is set and nobody holds it (an operator's ``override`` also covers
        that case, and is logged). Unknown SBCs raise UnknownSBCError.

        With ``include_shared`` (the default), boards that share hardware
        with ``sbc_name`` (see :meth:`sbcs_sharing_hardware_with`) are
        checked too, for someone else's claim only: ``require_claim``
        applies to the named board alone. A conflict there raises
        ClaimConflict carrying that board's claim. Only the named board's
        claim is heartbeated, and not at all with ``heartbeat=False``.
        """
        # Heartbeat only once every check has passed (a refused call
        # mustn't extend the claim), and only the named board's claim
        # (using A mustn't keep the caller's claim on a sharing B alive).
        claim = self._check_one_claim(sbc_name, actor, override, require_claim)
        if include_shared:
            for other in self.sbcs_sharing_hardware_with(sbc_name):
                try:
                    self._check_one_claim(other, actor, override, False)
                except UnknownSBCError:
                    continue  # deleted meanwhile: nothing left to protect
        if heartbeat and claim is not None and actor.holds(claim):
            self.touch_claim(claim)
        return claim

    def record_claim_refusal(
        self,
        sbc_name: str,
        reason: str,
        *,
        claim: Optional[Claim] = None,
        attempted: Optional[str] = None,
        released_claim: Optional[int] = None,
    ) -> None:
        """Record that a call on ``sbc_name`` was refused over a claim
        (#60): ``claim_refused``, result ``forbidden``. ``reason`` is
        ``claimed`` (someone else's ``claim``, possibly on a board sharing
        its hardware), ``claim_required``, ``not_operator`` (an agent's
        force-release), ``not_claimant`` (releasing or renewing someone
        else's claim) or ``nonfunctional_unacknowledged`` (a claim on a
        board requiring an acknowledgement after its last release said
        ``functional: no``, #84 §7; ``released_claim`` is that release's
        claim id);
        ``attempted`` names the tool, command or route. The front ends call
        this where they refuse, never for checks that only look."""
        details: dict = {
            "reason": reason,
            "attempted": attempted,
            "released_claim": released_claim,
        }
        if claim is not None:
            details.update(holder=claim.agent_name, claim=claim.id)
            if claim.sbc_name and claim.sbc_name != sbc_name:
                details["held_board"] = claim.sbc_name
        try:  # like emit, never let recording break the refusal itself
            row = self.db.execute_one("SELECT id FROM sbcs WHERE name = ?", (sbc_name,))
        except Exception:  # noqa: BLE001
            logger.warning("claim refusal on %s: board lookup failed", sbc_name)
            row = None
        audit.emit(
            self.db,
            action="claim_refused",
            entity_type="sbc",
            entity_id=row["id"] if row else None,
            entity_name=sbc_name,
            result="forbidden",
            details={k: v for k, v in details.items() if v is not None},
        )

    def record_override_refusal(self, sbc_name: str, attempted: Optional[str]) -> None:
        """Record a non-operator's refused force-release of ``sbc_name``'s
        claim, when there is one to release (a typo or an unclaimed board
        is not a claim refusal)."""
        self._record_refusal_of_held(sbc_name, "not_operator", attempted)

    def record_not_claimant(self, sbc_name: str, attempted: Optional[str]) -> None:
        """Record a refused release or renewal of someone else's claim on
        ``sbc_name`` (``not_claimant``)."""
        self._record_refusal_of_held(sbc_name, "not_claimant", attempted)

    def _record_refusal_of_held(
        self, sbc_name: str, reason: str, attempted: Optional[str]
    ) -> None:
        try:
            claim = self.get_active_claim(sbc_name)
        except Exception:  # noqa: BLE001 - unknown board, or lookup failed
            claim = None
        if claim is not None:
            self.record_claim_refusal(
                sbc_name, reason, claim=claim, attempted=attempted
            )

    def check_claims_of(
        self, sbc_names: Iterable[str], actor: ClaimActor, *, override: bool = False
    ) -> None:
        """:meth:`check_claim` for boards a call reaches only through
        shared hardware (wiring a claimed board's plug to another board,
        driving a relay bound to it): someone else's claim refuses, but
        ``require_claim`` doesn't apply, nothing is heartbeated and their
        own sharers aren't followed. Boards deleted meanwhile are skipped."""
        for name in sorted({n for n in sbc_names if n}):
            try:
                self.check_claim(
                    name,
                    actor,
                    override=override,
                    include_shared=False,
                    heartbeat=False,
                )
            except UnknownSBCError:
                continue

    def sbcs_bound_to_channels(
        self, channel_ids: Iterable[int], *, same_device: bool = True
    ) -> list[str]:
        """SBCs bound to one of these actuator channels: a relay wired to a
        board's reset or power is part of that board (D013).
        ``same_device`` also covers other actuator records for the same
        relay board (needed when driving a channel, not when deleting a
        record)."""
        channel_ids = set(channel_ids)
        if not channel_ids:
            return []
        if same_device:
            channel_ids = self.channels_on_same_device(channel_ids)
        names = {b.sbc_name for b in self.list_bindings(channel_ids=channel_ids)}
        names.discard(None)
        return sorted(names)

    def new_claim_conflict(
        self, sbc_name: str, actor: ClaimActor, grace_seconds: int
    ) -> Optional[Claim]:
        """The claim that stops ``actor`` claiming ``sbc_name``, or None.

        First the board's own open claim if someone else holds it, while
        active or inside its grace period (only its holder may re-claim it
        then; past the grace :meth:`claim_sbc` sweeps it). Then another
        user's active claim on a board sharing its hardware: the new claim
        would let ``actor`` drive that board. The actor's own claim is not
        returned (callers renew it). Unknown SBCs raise UnknownSBCError.
        """
        own = self.get_open_claim(sbc_name)
        if own is not None and not actor.holds(own):
            cutoff = timeutil.now() - timedelta(seconds=grace_seconds)
            # Same test as claim_sbc's sweep (expires_at < now - grace).
            if own.expires_at is not None and own.expires_at >= cutoff:
                return own
        for other in self.sbcs_sharing_hardware_with(sbc_name):
            try:
                claim = self.get_active_claim(other)
            except UnknownSBCError:
                continue
            if claim is not None and not actor.holds(claim):
                return claim
        return None

    def _check_one_claim(
        self,
        sbc_name: str,
        actor: ClaimActor,
        override: bool,
        require_claim: bool,
    ) -> Optional[Claim]:
        """One board's part of check_claim; never heartbeats (check_claim
        does, once everything has passed)."""
        claim = self.get_active_claim(sbc_name)
        if claim is None:
            if not require_claim:
                return None
            if not override:
                try:
                    lapsed = self.lapsed_claim(
                        sbc_name,
                        actor,
                        since=timeutil.now() - timedelta(seconds=LAPSE_NOTICE_SECONDS),
                    )
                except UnknownSBCError:
                    raise
                except Exception:  # noqa: BLE001 - only enriches the refusal
                    logger.warning("lapsed-claim lookup on %s failed", sbc_name)
                    lapsed = None
                raise ClaimRequiredError(sbc_name, lapsed=lapsed)
            if not actor.operator:
                raise NotOperatorError(
                    f"Only operators may act on '{sbc_name}' without a claim"
                )
            self._audit_log(
                "claim_override",
                "sbc",
                self._require_sbc_id(sbc_name),
                sbc_name,
                "Acted on an unclaimed board without a claim (operator override)",
            )
            return None
        if actor.holds(claim):
            return claim
        if not override:
            raise ClaimConflict(claim)
        if not actor.operator:
            raise NotOperatorError(
                f"Only operators may override the claim on '{sbc_name}' "
                f"(held by '{claim.agent_name}')",
                claim=claim,
            )
        self._audit_log(
            "claim_override",
            "sbc",
            claim.sbc_id,
            sbc_name,
            f"Acted on a board claimed by {claim.agent_name} (operator override)",
        )
        return claim

    def record_release_request(
        self, sbc_name: str, requested_by: str, reason: str
    ) -> ClaimRequest:
        """Record a polite release request against the active claim.
        Raises InvalidClaimTextError for text with no UTF-8 form."""
        check_claim_text(reason=reason, agent_name=requested_by)
        claim = self.get_active_claim(sbc_name)
        if claim is None:
            raise ClaimNotFoundError(f"No active claim on SBC '{sbc_name}'")
        request_id = self.db.execute_insert(
            """
            INSERT INTO claim_requests (claim_id, requested_by, reason)
            VALUES (?, ?, ?)
            """,
            (claim.id, requested_by, reason),
        )
        audit.emit(
            self.db,
            action="release_request",
            entity_type="sbc",
            entity_id=claim.sbc_id,
            entity_name=sbc_name,
            details={
                "message": f"{requested_by} asked {claim.agent_name} to release: "
                f"{reason}",
                "claim": claim.id,
            },
        )
        row = self.db.execute_one(
            "SELECT * FROM claim_requests WHERE id = ?", (request_id,)
        )
        return ClaimRequest.from_row(row)

    def _get_claim_by_id(self, claim_id: int) -> Optional[Claim]:
        row = self.db.execute_one(
            """
            SELECT c.*, s.name AS sbc_name
            FROM claims c JOIN sbcs s ON s.id = c.sbc_id
            WHERE c.id = ?
            """,
            (claim_id,),
        )
        if not row:
            return None
        claim = Claim.from_row(row)
        if claim.released_at is None:
            self._load_pending_requests(claim)
        return claim

    # --- Device custody (#84, #85) ---

    def observed_state(self, sbc: SBC, since: Optional[datetime] = None) -> dict:
        """What labctl last recorded about ``sbc``'s hardware, without
        probing anything (#84 §2): stored with a release statement.

        Args:
            sbc: The board (with its SDWire loaded, as get_sbc gives it).
            since: Start of the claim; ``image_flashed`` looks no earlier.

        Returns:
            ``{"power", "relays", "sdwire", "image_flashed"}``:

            - ``power``: ``{"state": on|off|unknown, "at", "source":
              action|monitor}`` from the newer of the latest power action
              recorded on the board (shared-outlet echoes included; one
              that failed or was interrupted leaves ``unknown``) and the
              monitor's last observation; None if neither.
            - ``relays``: each binding of the board with its channel's last
              written state (``[]`` without bindings).
            - ``sdwire``: None without an SDWire; else its name and the
              position the latest recorded switch, flash or file update
              left the card in (on any board now sharing the device, since
              that board was given it), None if none is on record or the
              latest switch failed.
            - ``image_flashed``: the latest successful flash of the board's
              card since ``since`` (through any board sharing its SDWire,
              as for ``sdwire``): image name and sha256 (None: the
              activity log doesn't record one), else None.
        """
        return {
            "power": self._observed_power(sbc),
            "relays": self._observed_relays(sbc),
            "sdwire": self._observed_sdwire(sbc),
            "image_flashed": self._observed_flash(sbc, since),
        }

    def _latest_board_event(
        self,
        sbc_id: int,
        sbc_name: str,
        actions: Iterable[str],
        extra: str = "",
        extra_params: tuple = (),
    ) -> Optional[sqlite3.Row]:
        """The latest non-refused event of these actions on a board (by id,
        or by name for a row recorded without one), with ``extra`` SQL
        conditions.

        Latest by row id, the order things were recorded in: a row whose
        time can't be read (#101) keeps its place, so it neither hides a
        later event nor leaves an older one to pass for the latest.

        Each half reads idx_audit_log_entity (which ends in the row id)
        newest first and stops at the first match (an OR of the two would
        read every row of the kind and sort them).
        """
        actions = list(actions)
        cond = (
            f"action IN ({', '.join('?' * len(actions))})"
            f" AND result != 'forbidden' {extra}"
            " ORDER BY id DESC LIMIT 1"
        )
        cols = "SELECT action, result, logged_at, details, id FROM audit_log"
        return self.db.execute_one(
            f"SELECT * FROM ({cols} WHERE entity_type = 'sbc' AND entity_id = ?"
            f" AND {cond}) UNION ALL SELECT * FROM ({cols}"
            " WHERE entity_type = 'sbc' AND entity_id IS NULL"
            f" AND entity_name = ? AND {cond})"
            " ORDER BY id DESC LIMIT 1",
            (sbc_id, *actions, *extra_params, sbc_name, *actions, *extra_params),
        )

    def _recorded_between(self, row_id: int) -> tuple[datetime, Optional[datetime]]:
        """When an activity row whose own time can't be read was made: no
        earlier than the last readable time before it, no later than the
        first one after it (None: none yet)."""

        def nearest(where: str) -> Optional[datetime]:
            rows = self.db.execute(
                f"SELECT logged_at FROM audit_log WHERE {where} LIMIT 100", (row_id,)
            )
            times = (timeutil.from_db(r["logged_at"]) for r in rows)
            return next((t for t in times if t is not None), None)

        before = nearest("id < ? ORDER BY id DESC")
        return before or _EARLIEST, nearest("id > ? ORDER BY id")

    def _observed_power(self, sbc: SBC) -> Optional[dict]:
        row = self._latest_board_event(sbc.id, sbc.name, _POWER_AFTER)
        candidates = []
        if row is not None:
            candidates.append(
                {
                    "state": (
                        _POWER_AFTER[row["action"]]
                        if row["result"] == "ok"
                        else "unknown"
                    ),
                    "at": timeutil.from_db(row["logged_at"]),
                    "source": "action",
                }
            )
        monitor_at = timeutil.from_db(sbc.last_power_at)
        if sbc.last_power_state and monitor_at is not None:
            state = sbc.last_power_state.lower()
            candidates.append(
                {
                    "state": state if state in ("on", "off") else "unknown",
                    "at": monitor_at,
                    "source": "monitor",
                }
            )
        if not candidates:
            return None
        # On a tie (the monitor's time is to the second) the action wins:
        # it is what someone did, the observation may predate it.
        if len(candidates) == 2 and candidates[0]["at"] is None:
            # The action's stored time can't be read (#101): it is placed by
            # the activity around it. A reading from that span may be from
            # before or after the action, so if they differ, which holds
            # now is unknown.
            action, monitor = candidates
            after, before = self._recorded_between(row["id"])
            if before is not None and monitor["at"] > before:
                newest = monitor
            elif monitor["at"] <= after or monitor["state"] == action["state"]:
                newest = action
            else:
                newest = {**action, "state": "unknown"}
        else:
            newest = max(candidates, key=lambda c: (c["at"], c["source"] == "action"))
        return {**newest, "at": timeutil.iso(newest["at"])}

    def _observed_relays(self, sbc: SBC) -> list[dict]:
        rows = self.db.execute(
            "SELECT b.purpose, a.name AS actuator, c.channel_index, c.last_state"
            " FROM bindings b"
            " JOIN actuator_channels c ON c.id = b.actuator_channel_id"
            " JOIN actuators a ON a.id = c.actuator_id"
            " WHERE b.sbc_id = ? ORDER BY b.purpose",
            (sbc.id,),
        )
        return [
            {
                "purpose": r["purpose"],
                "actuator": r["actuator"],
                "channel": r["channel_index"],
                "state": r["last_state"],
            }
            for r in rows
        ]

    def _sdwire_given_at(self, sbc_id: int, sbc_name: str, device_id: int) -> int:
        """The activity row that gave the board the SDWire it has now
        (``device_id``): its card events are the rows after it. 0 when it
        isn't on record. By row id, the order things were recorded in, so
        a row whose time is damaged (#101) is still a cutoff.

        Assigning the device a board already has is recorded too, but the
        card stayed the same, so it is no cutoff (#98). Reading the board's
        assignment rows from the newest back, the cutoff is the first
        assignment of ``device_id`` that gave the board the device:

        - its row says the board had another device, or none
          (``previous_device_id``); or
        - for a row from before that was recorded, the row before it is an
          unassignment (which has no device id) or names another device
          (``entity_id`` is the device assigned), or there is none. A lone
          old row may be a repeat whose first assignment was pruned (30
          days); it counts as the cutoff, since what came before may be
          another card's.

        Assignment rows say whose they are by ``sbc_id``. Those from before
        that was recorded only name the board, so they are found under every
        name it has had: those its own rows carry (a rename is one, and so is
        any card event). Another board may have used such a name: such a
        row is this board's if it names the board as the board's own rows
        did at that point.

        Recording is best effort, so there may be no such row, though the
        board has the device. The cutoff is then the ``created_at`` of its
        ``sdwire_assignments`` row (#96): the board didn't have this
        assignment before that. One case isn't seen: the board had the
        device, was given another and then this one again, and neither
        change could be recorded. Checking the time always would show it,
        but a clock set back would then hide real card events.
        """
        own = (
            "SELECT entity_name FROM audit_log WHERE entity_type = 'sbc'"
            " AND entity_id = ? AND entity_name IS NOT NULL"
        )
        names = {
            r["entity_name"]
            for r in self.db.execute(
                "SELECT DISTINCT entity_name FROM audit_log"
                " WHERE entity_type = 'sbc' AND entity_id = ?"
                " AND entity_name IS NOT NULL",
                (sbc_id,),
            )
        } | {sbc_name}
        rows = self.db.execute(
            "SELECT id, action, entity_id, entity_name, details,"
            f" COALESCE(({own} AND id < a.id ORDER BY id DESC LIMIT 1),"
            f" ({own} AND id > a.id ORDER BY id LIMIT 1), ?) AS name_then"
            " FROM audit_log a WHERE entity_type = 'sdwire'"
            f" AND (entity_name IN ({', '.join('?' * len(names))})"
            " OR details LIKE ?)"  # narrowed down; read exactly below
            " AND action IN ('assign', 'remove') AND result = 'ok'"
            " ORDER BY id DESC",
            (sbc_id, sbc_id, sbc_name, *sorted(names), f'%"sbc_id":{sbc_id}%'),
        )
        oldest, repeat = 0, False
        for row in rows:
            details = json_object(row["details"]) or {}
            if "sbc_id" in details:
                if details["sbc_id"] != sbc_id:
                    continue
            elif row["entity_name"] != row["name_then"]:
                continue
            if row["action"] != "assign" or row["entity_id"] != device_id:
                # The assignment itself may be missing (recording is best
                # effort): the oldest row naming the device is the first
                # sign of it, and what came before may be another card's.
                return oldest or max(row["id"], self._last_row_before_sdwire(sbc_id))
            oldest = row["id"]
            if "previous_device_id" not in details:
                repeat = False
            elif details["previous_device_id"] != device_id:
                return row["id"]
            else:
                repeat = True  # the assignment is further back
        if oldest and not repeat:
            return oldest
        return self._last_row_before_sdwire(sbc_id)

    def _last_row_before_sdwire(self, sbc_id: int) -> int:
        """The activity row recorded last before the board was given the
        SDWire it has (its ``sdwire_assignments`` row's ``created_at``; in
        a row last changed before #96, when it was first given one, which
        is no later); 0 without one. A row in the same millisecond, or the
        same second for such an older time, is taken as before it: a card
        moved then is at an unknown position, not at the old card's."""
        given = self.db.execute_one(
            "SELECT created_at FROM sdwire_assignments WHERE sbc_id = ?", (sbc_id,)
        )
        at = timeutil.from_db(given["created_at"]) if given else None
        if at is None:
            return 0
        if "." not in str(given["created_at"]):
            at += timedelta(milliseconds=999)
        rows = self.db.execute(
            "SELECT id, logged_at FROM audit_log WHERE logged_at <= ?"
            " ORDER BY logged_at DESC, id DESC LIMIT 100",
            (timeutil.to_db_ms(at),),
        )
        # The first whose time can be read (#101).
        return next((r["id"] for r in rows if timeutil.from_db(r["logged_at"])), 0)

    def _latest_card_event(
        self,
        sbc: SBC,
        actions: Iterable[str],
        extra: str = "",
        params: tuple = (),
    ) -> Optional[sqlite3.Row]:
        """The latest event of these actions on ``sbc``'s SD card.

        The SDWire is one physical mux: a board sharing it moves and writes
        this board's card too. Each board's events count only since it was
        given the device (:meth:`_sdwire_given_at`): assigning it the same
        device again doesn't hide what it did before (#98).
        Without an SDWire, the board's own events.
        """
        if sbc.sdwire is None:
            return self._latest_board_event(sbc.id, sbc.name, actions, extra, params)
        boards = self.db.execute(
            "SELECT s.id, s.name FROM sdwire_assignments a"
            " JOIN sbcs s ON s.id = a.sbc_id WHERE a.sdwire_device_id = ?",
            (sbc.sdwire.id,),
        )
        rows = [
            self._latest_board_event(
                board["id"],
                board["name"],
                actions,
                extra + " AND id > ?",
                (
                    *params,
                    self._sdwire_given_at(board["id"], board["name"], sbc.sdwire.id),
                ),
            )
            for board in boards
        ]
        rows = [r for r in rows if r is not None]
        return max(rows, key=lambda r: r["id"], default=None)

    def _observed_sdwire(self, sbc: SBC) -> Optional[dict]:
        if sbc.sdwire is None:
            return None
        switches = ", ".join(f"'{a}'" for a in _SDWIRE_SWITCHES)
        # A failed flash or update doesn't move the card; only a failed
        # switch leaves its position unknown.
        row = self._latest_card_event(
            sbc, _SDWIRE_AFTER, f"AND (result = 'ok' OR action IN ({switches}))"
        )
        if row is None:
            return {"device": sbc.sdwire.name, "position": None, "at": None}
        return {
            "device": sbc.sdwire.name,
            "position": _SDWIRE_AFTER[row["action"]] if row["result"] == "ok" else None,
            "at": timeutil.iso(timeutil.from_db(row["logged_at"])),
        }

    def _observed_flash(self, sbc: SBC, since: Optional[datetime]) -> Optional[dict]:
        extra, params = "AND result = 'ok'", ()
        if since is not None:
            # logged_at is to the millisecond: compare at that precision.
            extra += " AND logged_at >= ?"
            params = (timeutil.to_db_ms(since),)
        row = self._latest_card_event(sbc, ["flash_image"], extra, params)
        if row is None:
            return None
        details = json_object(row["details"]) or {}
        image = details.get("image")
        return {
            "image": image,
            "sha256": details.get("sha256")
            or self._uploaded_sha256(image, details.get("file_id")),
            "at": timeutil.iso(timeutil.from_db(row["logged_at"])),
        }

    def _uploaded_sha256(self, image: object, flashed_id: object) -> Optional[str]:
        """The sha256 of the uploaded image (D014) that was flashed; else
        None.

        The flash records the file's name and identity (file_id: device,
        inode, mtime, size). The upload record of that name counts only if
        it describes that very file: a host file of the same name (stdio)
        has another identity, and an upload that replaced the file since
        has a new one. Without a recorded identity the hash is unknown.
        """
        if not isinstance(image, str) or not image:
            return None
        if not isinstance(flashed_id, str) or not flashed_id:
            return None
        row = self.db.execute_one(
            "SELECT sha256 FROM images WHERE name = ? AND file_id = ?",
            (image, flashed_id),
        )
        return row["sha256"] if row else None

    def _custody_baseline_claim(
        self, sbc_id: int, custody: str, now: datetime
    ) -> Optional[sqlite3.Row]:
        """``custody``'s latest ended claim on the board (id and ends),
        found on idx_claims_custody; None without one. A claim ended when
        it was released or its deadline passed (claim_end); a deadline
        stored to the second (before v16) is padded to compare as its
        time, as claim_end compares it."""
        return self.db.execute_one(
            "SELECT id, released_at, expires_at FROM claims"
            " WHERE sbc_id = ? AND custody_id = ?"
            " AND (released_at IS NOT NULL OR (CASE WHEN length(expires_at) = 19"
            " THEN expires_at || '.000000' ELSE expires_at END) < ?)"
            " ORDER BY id DESC LIMIT 1",
            (sbc_id, custody, self._fmt_ts(now)),
        )

    def _custody_start(
        self,
        sbc_id: int,
        custody: Optional[str],
        *,
        since: Optional[datetime],
        now: datetime,
        retention_days: int,
    ) -> tuple[datetime, Optional[int]]:
        """Where custody for ``custody`` starts, and its baseline claim's id
        (None with ``since`` or without one): ``since``; else the end of
        ``custody``'s latest ended claim (found on idx_claims_custody);
        else the horizon. select_claims picks the same. ``custody`` None
        (no identity) has no baseline claim."""
        if since is not None:
            return since, None
        if custody is None:
            return custody_horizon(now, retention_days), None
        baseline = self._custody_baseline_claim(sbc_id, custody, now)
        if baseline is None:
            return custody_horizon(now, retention_days), None
        released_at = timeutil.from_db(baseline["released_at"])
        expires_at = timeutil.from_db(baseline["expires_at"])
        end = claim_end(Claim(released_at=released_at, expires_at=expires_at), now)
        if end is None:  # not expected: the SQL above pads as claim_end compares
            return custody_horizon(now, retention_days), None
        return end, baseline["id"]

    def _custody_holders_where(
        self,
        custody: Optional[str],
        start: datetime,
        after_id: Optional[int],
        now: datetime,
    ) -> tuple[str, tuple]:
        """SQL for select_claims' holders: others' claims after the
        baseline claim; else (``start`` is ``since`` or the horizon) those
        still holding the board or ending after ``start``. An end stored
        to the second (before v16) is padded to compare as its time.
        ``custody`` None (no identity): every claim is another's."""
        if custody is None:
            others, mine = "1", ()
        else:
            others, mine = "(c.custody_id IS NULL OR c.custody_id != ?)", (custody,)
        if after_id is not None:
            return f"{others} AND c.id > ?", (*mine, after_id)

        def at(column: str) -> str:
            return (
                f"(CASE WHEN length(c.{column}) = 19"
                f" THEN c.{column} || '.000000' ELSE c.{column} END)"
            )

        x, n = self._fmt_ts(start), self._fmt_ts(now)
        sql = (
            f"{others} AND ((c.released_at IS NULL"
            f" AND ({at('expires_at')} >= ? OR {at('expires_at')} > ?))"
            f" OR (c.released_at IS NOT NULL AND {at('released_at')} > ?"
            f" AND {at('expires_at')} > ?))"
        )
        return sql, (*mine, n, x, x, x)

    def _board_claims(
        self,
        sbc_id: int,
        custody: Optional[str],
        *,
        start: datetime,
        after_id: Optional[int],
        now: datetime,
        holders_of: Optional[tuple[frozenset[str], frozenset[str]]] = None,
        newest: int = CUSTODY_COMPACT_MAX_HOLDERS,
    ) -> tuple[list[Claim], set[tuple[int, str]]]:
        """The claims on a board that custody for ``custody`` can use,
        oldest first (select_claims picks from them).

        Those are the claims from ``custody``'s baseline claim
        (``after_id``) on and every claim ending in or after ``start`` or
        still open, plus the last claim ended (the warning) and the last
        one released (the fingerprint). Older claims can't change the
        block, and a busy board has tens of thousands.

        With ``holders_of`` (session ids, owners) only those holders'
        claims among them, plus the baseline claim and the ``newest``
        holders (CUSTODY_COMPACT_MAX_HOLDERS; get_custody's ``max_holders``
        in full mode): enough for a block listing that many, whose holder
        count comes from SQL, when ``holders_of`` are the
        keys of every counted row's actor (no other claim can attribute a
        row: unattributed).

        Also returns the ends stored to the second, as (claim id, column)
        for ``released_at`` and ``expires_at``. Before schema v16 these
        were written by CURRENT_TIMESTAMP, which has no fraction.
        ``_fmt_ts`` always writes one.
        """
        # A second earlier: an end stored to the second (before v16) sorts
        # before the same second with a fraction, and covers all of it.
        floor = self._fmt_ts(
            start - timedelta(seconds=1)
            if start > _EARLIEST + timedelta(seconds=1)
            else start
        )
        select = (
            "SELECT c.*, s.name AS sbc_name"
            " FROM claims c JOIN sbcs s ON s.id = c.sbc_id WHERE c.sbc_id = ?"
        )
        whose, whose_params = "", ()
        if holders_of is not None:
            sessions, owners = (sorted(keys) for keys in holders_of)
            whose = (
                f" AND (c.session_id IN ({', '.join('?' * len(sessions))})"
                f" OR c.owner IN ({', '.join('?' * len(owners))}))"
            )
            whose_params = (*sessions, *owners)
        parts = [
            (
                select + " AND c.expires_at >= ?"
                " AND (c.released_at IS NULL OR c.released_at >= ?)" + whose,
                (sbc_id, floor, floor, *whose_params),
            ),
            (select + " ORDER BY c.id DESC LIMIT 2", (sbc_id,)),
            (
                select + " AND c.release_reason = ? ORDER BY c.id DESC LIMIT 1",
                (sbc_id, ReleaseReason.RELEASED.value),
            ),
        ]
        if after_id is not None:
            parts.append(
                (select + " AND c.id >= ?" + whose, (sbc_id, after_id, *whose_params))
            )
            parts.append((select + " AND c.id = ?", (sbc_id, after_id)))
        if holders_of is not None:
            where, params = self._custody_holders_where(custody, start, after_id, now)
            parts.append(
                (
                    f"{select} AND {where} ORDER BY c.id DESC LIMIT ?",
                    (sbc_id, *params, newest),
                )
            )
        found: dict[int, sqlite3.Row] = {}
        for sql, params in parts:
            for row in self.db.execute(sql, params):
                found[row["id"]] = row
        rows = [found[i] for i in sorted(found)]
        to_the_second = {
            (r["id"], column)
            for r in rows
            for column in ("released_at", "expires_at")
            if r[column] and "." not in str(r[column])
        }
        return [Claim.from_row(r) for r in rows], to_the_second

    def _custody_holder_count(
        self,
        sbc_id: int,
        custody: Optional[str],
        start: datetime,
        after_id: Optional[int],
        now: datetime,
    ) -> int:
        """How many holders select_claims would find (the compact block's
        count, without building them)."""
        where, params = self._custody_holders_where(custody, start, after_id, now)
        row = self.db.execute_one(
            f"SELECT COUNT(*) AS n FROM claims c WHERE c.sbc_id = ? AND {where}",
            (sbc_id, *params),
        )
        return int(row["n"]) if row else 0

    def _custody_board_map(self, sbc: SBC) -> BoardMap:
        """How to place an activity row on ``sbc`` or on a board sharing
        its hardware. It uses the current configuration: a row about a plug
        or binding that has since moved is placed where it is now."""
        shares = self.hardware_sharers(sbc.name)
        sharers = set().union(*shares.values())
        ids: dict[int, str] = {sbc.id: sbc.name}
        for name in sharers:
            other = self.get_sbc_by_name(name)
            if other is not None:
                ids[other.id] = name
        marks = ", ".join("?" * len(ids))
        ports = {
            r["id"]: ids[r["sbc_id"]]
            for r in self.db.execute(
                f"SELECT id, sbc_id FROM serial_ports WHERE sbc_id IN ({marks})",
                tuple(ids),
            )
        }
        # Relay channels on this board's relays: its own, and the same-index
        # channels of other records for the same relay board. A sharing
        # board's binding on another channel is not shared.
        every_binding = self.list_bindings()
        bindings = [b for b in every_binding if b.sbc_id in ids]
        own = {b.actuator_channel_id for b in bindings if b.sbc_id == sbc.id}
        shared = self.channels_on_same_device(own)
        channels: dict[int, set[str]] = {}
        unshared: set[int] = set()
        for binding in bindings:
            if binding.actuator_channel_id not in shared:
                unshared.add(binding.id)
                continue
            for cid in self.channels_on_same_device({binding.actuator_channel_id}):
                channels.setdefault(cid, set()).add(ids[binding.sbc_id])
        return BoardMap(
            board=sbc.name,
            names=frozenset({sbc.name, *sharers}),
            shares={kind: frozenset(names) for kind, names in shares.items()},
            ids=ids,
            ports=ports,
            channels={cid: frozenset(n) for cid, n in channels.items()},
            unshared_bindings=frozenset(unshared),
            bindings={
                **self._deleted_binding_boards(),
                **{b.id: b.sbc_name for b in every_binding if b.sbc_name},
            },
            boards=frozenset(
                r["name"] for r in self.db.execute("SELECT name FROM sbcs")
            ),
        )

    def _deleted_binding_boards(self) -> dict[int, str]:
        """The board (by its name now) each deleted binding was on, by
        binding id, as its ``delete`` row says (#96). Left out: bindings
        whose row doesn't say (from before that was recorded), or whose
        board is gone.

        The binding ids in the activity log are stepped through, one index
        seek each: every board's straps are binding rows, too many to read.
        For the same reason only a binding's last rows are searched: nothing
        but an action under way then can come after its ``delete``.
        """
        rows = self.db.execute(
            "WITH RECURSIVE logged(id) AS ("
            "SELECT MIN(entity_id) FROM audit_log WHERE entity_type = 'binding'"
            " UNION ALL SELECT (SELECT MIN(entity_id) FROM audit_log"
            " WHERE entity_type = 'binding' AND entity_id > logged.id)"
            " FROM logged WHERE id IS NOT NULL)"
            " SELECT l.id, (SELECT details FROM (SELECT action, details FROM audit_log"
            " WHERE entity_type = 'binding' AND entity_id = l.id"
            " ORDER BY logged_at DESC LIMIT 20) WHERE action = 'delete' LIMIT 1)"
            " AS details"
            " FROM logged l WHERE l.id IS NOT NULL"
            " AND NOT EXISTS (SELECT 1 FROM bindings b WHERE b.id = l.id)"
        )
        names = {r["id"]: r["name"] for r in self.db.execute("SELECT * FROM sbcs")}
        placed = ((r["id"], names.get(row_sbc_id(r))) for r in rows)
        return {binding_id: name for binding_id, name in placed if name}

    def _custody_activity(
        self, start: datetime, board_map: BoardMap
    ) -> list[sqlite3.Row]:
        """The CUSTODY_ACTIONS rows, not refused, logged in or after
        ``start``'s millisecond, about ``board_map``'s boards. A row in
        ``start``'s millisecond is included: ``start`` is usually a release,
        and the row may come after it (the caller's own rows there are
        under its own claim, and are dropped later).

        The query is a UNION ALL of index lookups, one per kind of row,
        each bounded by ``start`` in the index, so it reads the rows about
        these boards in the window, not the lab's:

        - on idx_audit_log_entity_time (entity_type, entity_id,
          logged_at): ``sbc`` rows by the boards' ids (rows with no entity
          id by name), ``serial_port`` rows by the boards' port ids (a
          removal, with no entity id, by name), and ``actuator_channel``
          rows by the channel ids on this board's relays;
        - on idx_audit_log_entity_name_time (entity_type, entity_name,
          logged_at): ``power_plug``, ``network_address`` and ``sdwire``
          rows by the boards' names, and ``binding`` rows by their names
          (``<board>:<purpose>``). A board's rows under a name it had
          before (#96) are found by the board id in their details
          (``sbc_id``): among the rows of the kind's other names, stepped
          through (``other_names``); configuration changes, so few. A
          binding's are found by the binding's id. Every board's
          ``pre_power_apply`` rows are binding rows, as many as its
          power-ons, so the binding names are found first: the
          ``binding_names`` CTE steps through the distinct names in each
          ``<board>:`` range of the index, one seek per name (MIN over the
          range above the last name found), and the rows are then read by
          exact name from ``start`` on.

        The query names no index (no ``INDEXED BY``): SQLite's planner
        picks these two on its own, with or without ANALYZE statistics
        (tests/unit/test_manager.py checks the plan on a populated log),
        and a database missing one of them still answers, only slower.

        :func:`labctl.core.custody.counted_rows` places each row exactly.
        """
        names = sorted(board_map.names)
        start_ms = timeutil.to_db_ms(start)
        branches: list[str] = []
        params: list = []

        def marks(values: Sequence[object]) -> str:
            return ", ".join("?" * len(values))

        def lookup(kind: str, where: str, values: Sequence[object]) -> None:
            actions = sorted({a for a, t in CUSTODY_ACTIONS if t == kind})
            branches.append(
                "SELECT action, entity_type, entity_id, entity_name, details,"
                " logged_at, actor FROM audit_log"
                f" WHERE entity_type = ? AND {where} AND logged_at >= ?"
                f" AND result != 'forbidden' AND action IN ({marks(actions)})"
            )
            params.extend([kind, *values, start_ms, *actions])

        for kind, ids in (
            ("sbc", board_map.ids),
            ("serial_port", board_map.ports),
            ("actuator_channel", board_map.channels),
        ):
            if ids:
                lookup(kind, f"entity_id IN ({marks(ids)})", sorted(ids))
        # A board's rows with no entity id (a removal: _audit_removal) by name.
        lookup("sbc", f"entity_id IS NULL AND entity_name IN ({marks(names)})", names)
        # Port rows by the board's name too, whatever their id: an assign
        # to a port since removed (or logged before its id was read back)
        # names the board. row_boards places them by name as well. Rows
        # the id lookup above finds are left out (UNION ALL).
        where = f"entity_name IN ({marks(names)})"
        values: list[object] = list(names)
        if board_map.ports:
            ports = sorted(board_map.ports)
            where += f" AND (entity_id IS NULL OR entity_id NOT IN ({marks(ports)}))"
            values.extend(ports)
        lookup("serial_port", where, values)
        for kind in ("power_plug", "network_address", "sdwire"):
            lookup(kind, f"entity_name IN ({marks(names)})", names)
        # The same kinds of row under a name one of the boards had before:
        # the row says whose it is (#96). LIKE only narrows them down (the
        # details of old rows may not be JSON): row_boards reads the id.
        for kind in ("serial_port", "power_plug", "network_address", "sdwire"):
            where = (
                "entity_name IN (SELECT name FROM other_names"
                f" WHERE kind = '{kind}' AND name NOT IN ({marks(names)}))"
                f" AND ({' OR '.join(['details LIKE ?'] * len(board_map.ids))})"
            )
            values = [*names, *(f'%"sbc_id":{i}%' for i in sorted(board_map.ids))]
            if kind == "serial_port" and board_map.ports:
                ports = sorted(board_map.ports)
                where += (
                    f" AND (entity_id IS NULL OR entity_id NOT IN ({marks(ports)}))"
                )
                values.extend(ports)
            lookup(kind, where, values)
        # The board's own pre_power straps don't count on it (its power
        # action does: counted_rows), and a busy board has one per power-on
        # per strap: left out here rather than read and dropped.
        not_strap = " AND NOT (action = 'pre_power_apply' AND {})"
        board = board_map.board
        # The boards' bindings by id: their rows are found whatever the
        # board was called then (#96), and left out of those by name.
        known = sorted(i for i, n in board_map.bindings.items() if n in names)
        own = [i for i in known if board_map.bindings[i] == board]
        if known:
            where = f"entity_id IN ({marks(known)})"
            if own:
                where += not_strap.format(f"entity_id IN ({marks(own)})")
            lookup("binding", where, known + own)
        # Other (deleted) bindings by name. The board's own straps are those
        # in its "<board>:" name range, unless another board's name starts
        # with that, as row_boards places them by the longest name.
        where = "entity_name IN (SELECT name FROM binding_names WHERE name IS NOT NULL)"
        values = list(known)
        if known:
            where += f" AND (entity_id IS NULL OR entity_id NOT IN ({marks(known)}))"
        if not any(n.startswith(f"{board}:") for n in board_map.boards | set(names)):
            where += not_strap.format("entity_name >= ? AND entity_name < ?")
            values.extend([f"{board}:", f"{board};"])
        lookup("binding", where, values)
        # "<board>:" <= name < "<board>;" (";" follows ":"): the board's
        # binding names, whatever the purpose.
        ranges = [v for n in names for v in (f"{n}:", f"{n};")]
        step = (
            "(SELECT MIN(entity_name) FROM audit_log"
            " WHERE entity_type = 'binding' AND entity_name {} AND entity_name < {})"
        )
        first = step.format(">= lo", "hi")
        after = step.format("> binding_names.name", "binding_names.hi")
        cte = (
            "WITH RECURSIVE binding_ranges(lo, hi) AS"
            f" (VALUES {', '.join(['(?, ?)'] * len(names))}),"
            f" binding_names(name, hi) AS (SELECT {first}, hi FROM binding_ranges"
            f" UNION ALL SELECT {after}, hi FROM binding_names"
            " WHERE name IS NOT NULL),"
            # Every name the kinds' rows have, one seek per name.
            " other_names(kind, name) AS (VALUES ('serial_port', ''),"
            " ('power_plug', ''), ('network_address', ''), ('sdwire', '')"
            " UNION ALL SELECT kind, (SELECT MIN(entity_name) FROM audit_log"
            " WHERE entity_type = kind AND entity_name > other_names.name)"
            " FROM other_names WHERE name IS NOT NULL) "
        )
        return self.db.execute(cte + " UNION ALL ".join(branches), (*ranges, *params))

    def get_custody(
        self,
        sbc_name: str,
        custody_id: Optional[str],
        since: Union[str, datetime, None] = None,
        full: bool = False,
        *,
        retention_days: int = ACTIVITY_RETENTION_DAYS,
        board_history: bool = False,
        max_holders: Optional[int] = None,
        now: Optional[datetime] = None,
    ) -> dict:
        """What labctl recorded about ``sbc_name`` since ``custody_id``'s
        last claim on it ended (#84 §3, §5).

        This is the custody block. ``claim_sbc``'s callers return it, and
        ``get_custody``, ``labctl custody`` and
        ``GET /api/claims/<sbc>/custody`` show it.

        Only activity that went through labctl is recorded. Changes over
        SSH to the board's own OS, direct ser2net connections and work at
        the bench are not. So "no activity" means none on record. It never
        means the board is unchanged: compare the last fingerprint with
        the board before relying on what you remember.

        Definitions:
            - Own claims: this board's claims with this ``custody_id``.
            - Baseline claim: the latest own claim that has ended.
            - Baseline: when the baseline claim ended (a claim that ran out
              ended at its deadline). ``since`` replaces it.
            - Horizon: now minus min(``retention_days``,
              ACTIVITY_RETENTION_DAYS) days. Older history may be pruned.
            - ``history_complete``: there is a baseline, at or after the
              horizon.
            - ``holders_since``: claims by other custody ids made after the
              baseline claim. Claims on one board are exclusive, so claim
              order is time order, ties included. With ``since``, or with
              no baseline, they are the claims that held the board after
              that point (or after the horizon). A claim holding the board
              now is included. Newest first.
            - A holder's ``changes``: what it declared with
              :meth:`record_change`, in the order declared. Full mode lists
              every holder's (``[]`` for none), each ``{category,
              description, revert_hint, recorded_at}``. Compact mode adds
              the key only to a listed holder that declared some, texts
              cut (:func:`labctl.core.custody.compact_block`), or their
              count when the texts don't fit; a block in which no listed
              holder declared any is the same as without the feature.
            - ``actions_since``: CUSTODY_ACTIONS rows from the baseline's
              millisecond on, on the board, or (hardware actions only) on
              a board sharing its hardware, when the action uses the
              hardware they share (custody.HARDWARE_USED). Refused rows
              don't count. A
              row made under an own claim is the caller's own work, and is
              dropped. A row made under a listed holder's claim is that
              holder's, and is dropped too. The rest are counted per
              (actor, via).
            - ``actions_by_period`` (full mode only): the rows of
              ``actions_since`` placed in time, newest first, one entry
              per period with actions: ``{"from", "to" (None: now),
              "during" (inside a holder's window), "actions"}``, the
              actions shaped as ``actions_since``. The periods are the
              holders' windows, the gaps between them, the gap from the
              start to the oldest holder and the one after the newest
              (:func:`labctl.core.custody.actions_by_period`). Summed over
              the periods, the counts are ``actions_since``'s.
            - An action whose stored time can't be read counts, at an
              unknown time (#101): never under a claim, and in a period of
              its own with ``time_unknown`` true.
            - ``activity_since_your_release``: any holder, any action, or
              incomplete history.
            - ``last_fingerprint``: from the board's most recent release.
            - ``warning``: the board's most recent ended claim (anyone's)
              ended without a statement, or was released as not
              functional. If that claim is the caller's own, the warning
              says "your last claim" or "you released it".

        Tying an action to a claim:
            - An action is tied to a claim by its actor, using the claim
              checks' rule (ClaimActor.for_activity). It is not tied by
              custody id: the activity log doesn't record one.
            - So an action by the caller between its claims counts.
              labctl can't tell it was the caller's.
            - Two MCP HTTP sessions under one user share one session ID
              (D015). While session A holds a claim, session B's action on
              the board is credited to A's claim. It isn't activity for A,
              nor for B if B's custody id is A's.

        Args:
            sbc_name: The board.
            custody_id: The custody identity to report for. It is a lookup
                key, normalized as a derived id is
                (:func:`normalize_custody_key`): stripped, refused
                characters escaped. So a stored id is found as stored, and a
                derived id is found from its raw source too. No length
                limit. Must be None with ``board_history``.
            since: An ISO-8601 timestamp (with an offset, or UTC) or a
                datetime, used as the baseline instead.
            full: Everything, untruncated. False gives the compact block.
            retention_days: ``claims.auto_prune_released_after_days``.
                Released claims older than this are gone.
            board_history: No identity: the board's history, nobody's
                custody (the web dashboard's timeline, #87). No claim is
                own, so there is no baseline (the window starts at
                ``since``, else the horizon), every claim in the window is
                a holder, no action is dropped as own work, and the
                warning names the last holder. ``custody_id`` must be
                None.
            max_holders: Full mode only: list at most this many holders,
                the newest (the web timeline's bound, #87). Only they and
                their declared changes are built, from the claims that can
                attribute a counted row plus the newest ``max_holders``
                (as the compact block is built), so the cost doesn't grow
                with the holders in the window. When some are left out the
                block also has ``holders_omitted`` (how many, from SQL) and
                ``actions_before_listed`` (the actions placed before the
                oldest listed holder, shaped as ``actions_since``, instead
                of their periods). ``actions_since`` stays complete. None:
                every holder (the CLI, REST and MCP).
            now: The current time (default: read here); the web detail
                page passes the one it also gives :meth:`custody_status`.

        Returns:
            The block.

            - Compact without activity: ``{"activity_since_your_release":
              false, "baseline", "history_complete": true}``, plus a short
              ``warning``. Under CUSTODY_UNCHANGED_MAX_CHARS.
            - Compact with activity: adds ``holders_since`` (at most 5;
              ``holders_more``), ``actions_since`` (``actions_more``) and
              ``last_fingerprint``. Texts are shortened. Within
              CUSTODY_COMPACT_MAX_BYTES.
            - Full: every key (``warning`` when it applies), all holders
              (each released one with its ``observed`` state, each with
              its ``changes``), all actions, and ``actions_by_period``.

        Raises:
            UnknownSBCError: No such board.
            InvalidCustodyIdError: ``custody_id`` is not a string, or is
                blank (without ``board_history``).
            ValueError: ``since`` is not a timestamp.
            TypeError: both ``custody_id`` and ``board_history`` given.
            ValueError: ``max_holders`` is not a positive int, or is given
                without ``full``.
        """
        if max_holders is not None and (
            not full
            or isinstance(max_holders, bool)
            or not isinstance(max_holders, int)
            or max_holders < 1
        ):
            raise ValueError("max_holders: a positive int, with full only")
        if board_history:
            if custody_id is not None:
                raise TypeError("get_custody: board_history takes no custody_id")
            custody = None
        else:
            custody = custody_key(custody_id)
        since_at = parse_since(since)
        # One read transaction: the claims, the board's hardware and the
        # activity rows come from one view of the database. A claim or
        # action recorded meanwhile is either all in it or not at all.
        with self.db.snapshot():
            sbc = self.get_sbc_by_name(sbc_name)
            if sbc is None:
                raise UnknownSBCError(f"SBC '{sbc_name}' does not exist")
            if now is None:
                now = timeutil.now()
            start, after_id = self._custody_start(
                sbc.id,
                custody,
                since=since_at,
                now=now,
                retention_days=retention_days,
            )
            board_map = self._custody_board_map(sbc)
            rows = counted_rows(self._custody_activity(start, board_map), board_map)
            bounded = not full or max_holders is not None
            holders_of = _row_holder_keys(rows) if bounded else None
            if holders_of is not None and sum(map(len, holders_of)) > _MAX_NAMED_KEYS:
                holders_of = None  # too many actors to name: build them all
            claims, to_the_second = self._board_claims(
                sbc.id,
                custody,
                start=start,
                after_id=after_id,
                now=now,
                holders_of=holders_of,
                newest=max_holders or CUSTODY_COMPACT_MAX_HOLDERS,
            )
            selection = select_claims(
                claims,
                to_the_second,
                custody,
                since=since_at,
                now=now,
                retention_days=retention_days,
            )
            if holders_of is not None:
                # Only the newest holders were built; count them all.
                selection = replace(
                    selection,
                    holders_total=self._custody_holder_count(
                        sbc.id, custody, start, after_id, now
                    ),
                )
            # Declared changes (#86), in the same snapshot: of every holder
            # in full, of the holders a compact block can list otherwise.
            limit = (max_holders if full else CUSTODY_COMPACT_MAX_HOLDERS) or None
            listed = selection.holders[:limit]
            changes = self._custody_changes([c.id for c in listed])
        return custody_block(
            selection, rows, full=full, changes=changes, max_holders=max_holders
        )

    # --- Actuator Operations ---

    def create_actuator(
        self,
        name: str,
        driver: DriverName,
        *,
        kind: ActuatorKind = ActuatorKind.RELAY,
        device_path: Optional[str] = None,
        vid: Optional[str] = None,
        pid: Optional[str] = None,
        serial_no: Optional[str] = None,
    ) -> Actuator:
        """Register a new actuator."""
        actuator_id = self.db.execute_insert(
            """
            INSERT INTO actuators
              (name, kind, driver, device_path, vid, pid, serial_no)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                name,
                kind.value,
                driver.value,
                device_path,
                vid,
                pid,
                serial_no,
            ),
        )
        self._audit_log(
            "create",
            "actuator",
            actuator_id,
            name,
            f"Registered actuator {name!r} (driver={driver.value})",
        )
        result = self.get_actuator(actuator_id)
        if result is None:
            raise RuntimeError(f"Failed to retrieve actuator {actuator_id}")
        return result

    def get_actuator(self, actuator_id: int) -> Optional[Actuator]:
        row = self.db.execute_one(
            "SELECT * FROM actuators WHERE id = ?", (actuator_id,)
        )
        if not row:
            return None
        actuator = Actuator.from_row(row)
        actuator.channels = self.list_actuator_channels(actuator.id)
        return actuator

    def get_actuator_by_name(self, name: str) -> Optional[Actuator]:
        row = self.db.execute_one("SELECT * FROM actuators WHERE name = ?", (name,))
        if not row:
            return None
        actuator = Actuator.from_row(row)
        actuator.channels = self.list_actuator_channels(actuator.id)
        return actuator

    def list_actuators(self) -> list[Actuator]:
        rows = self.db.execute("SELECT * FROM actuators ORDER BY name")
        actuators = [Actuator.from_row(r) for r in rows]
        # Batch-load channels.
        if actuators:
            ids = [a.id for a in actuators]
            placeholders = ",".join("?" for _ in ids)
            ch_rows = self.db.execute(
                f"SELECT * FROM actuator_channels WHERE actuator_id IN ({placeholders})"
                " ORDER BY actuator_id, channel_index",
                tuple(ids),
            )
            by_aid: dict[int, list[ActuatorChannel]] = {}
            for r in ch_rows:
                by_aid.setdefault(r["actuator_id"], []).append(
                    ActuatorChannel.from_row(r)
                )
            for a in actuators:
                a.channels = by_aid.get(a.id, [])
        return actuators

    def delete_actuator(self, actuator_id: int) -> bool:
        """Delete an actuator, its channels and the bindings on them.

        The bindings go by cascade, so each is recorded here as its
        board's ``delete`` ``binding`` (as :meth:`delete_binding` records
        it): losing a relay binding changes that board's configuration,
        which custody reports (#84 §3), and the actuator's own event names
        no board once its channels are gone.
        """
        actuator = self.get_actuator(actuator_id)
        if not actuator:
            return False
        # Capture channel IDs before the cascade-delete so we can drop
        # their per-channel locks afterwards. Without this the
        # process-local lock dict accumulates stale entries across
        # reprovisioning cycles.
        channel_ids = [ch.id for ch in actuator.channels]
        with self.db.connect() as conn:
            # Under the write lock, so the bindings recorded are exactly
            # those the cascade removes.
            self._begin_write(conn)
            bindings = conn.execute(
                "SELECT b.id, b.sbc_id, b.purpose, s.name AS sbc_name FROM bindings b"
                " JOIN actuator_channels c ON c.id = b.actuator_channel_id"
                " LEFT JOIN sbcs s ON s.id = b.sbc_id"
                " WHERE c.actuator_id = ? ORDER BY b.id",
                (actuator_id,),
            ).fetchall()
            count = conn.execute(
                "DELETE FROM actuators WHERE id = ?", (actuator_id,)
            ).rowcount
        if count > 0:
            for b in bindings:
                label = (
                    f"{b['sbc_name']}:{b['purpose']}" if b["sbc_name"] else b["purpose"]
                )
                self._audit_log(
                    "delete",
                    "binding",
                    b["id"],
                    label,
                    f"Removed binding {label} (actuator {actuator.name!r} deleted)",
                    sbc_id=b["sbc_id"],
                )
            self._audit_log(
                "delete",
                "actuator",
                actuator_id,
                actuator.name,
                f"Deleted actuator {actuator.name!r}",
            )
            # Lazy-import to avoid a manager → actuators → manager cycle
            # at module load time.
            try:
                from labctl.actuators.runtime import drop_channel_lock

                for cid in channel_ids:
                    drop_channel_lock(cid)
            except Exception:  # noqa: BLE001
                logger.debug(
                    "Failed to drop per-channel locks for actuator %d", actuator_id
                )
            return True
        return False

    def record_actuator_probe(self, actuator_id: int, result: str) -> None:
        """Stamp `last_probe_at` and `last_probe_result` on an actuator."""
        self.db.execute_modify(
            """
            UPDATE actuators
            SET last_probe_at = CURRENT_TIMESTAMP,
                last_probe_result = ?
            WHERE id = ?
            """,
            (result, actuator_id),
        )

    # --- Actuator Channel Operations ---

    def add_actuator_channel(
        self,
        actuator_id: int,
        channel_index: int,
        *,
        label: Optional[str] = None,
        default_state: ChannelState = ChannelState.OPEN,
    ) -> ActuatorChannel:
        channel_id = self.db.execute_insert(
            """
            INSERT INTO actuator_channels
              (actuator_id, channel_index, label, default_state)
            VALUES (?, ?, ?, ?)
            """,
            (actuator_id, channel_index, label, default_state.value),
        )
        actuator = self.get_actuator(actuator_id)
        actuator_name = actuator.name if actuator else None
        self._audit_log(
            "create",
            "actuator_channel",
            channel_id,
            f"{actuator_name}[{channel_index}]" if actuator_name else None,
            f"Added channel {channel_index} to {actuator_name!r}",
        )
        row = self.db.execute_one(
            "SELECT * FROM actuator_channels WHERE id = ?", (channel_id,)
        )
        if not row:
            raise RuntimeError(f"Failed to retrieve channel {channel_id}")
        return ActuatorChannel.from_row(row)

    def list_actuator_channels(self, actuator_id: int) -> list[ActuatorChannel]:
        rows = self.db.execute(
            "SELECT * FROM actuator_channels WHERE actuator_id = ?"
            " ORDER BY channel_index",
            (actuator_id,),
        )
        return [ActuatorChannel.from_row(r) for r in rows]

    def get_actuator_channel(
        self, actuator_id: int, channel_index: int
    ) -> Optional[ActuatorChannel]:
        row = self.db.execute_one(
            "SELECT * FROM actuator_channels"
            " WHERE actuator_id = ? AND channel_index = ?",
            (actuator_id, channel_index),
        )
        return ActuatorChannel.from_row(row) if row else None

    def update_channel_state(
        self,
        channel_id: int,
        last_state: ChannelState,
        *,
        bump_cycle_count: bool = True,
    ) -> None:
        """Stamp last_state, last_changed_at, and increment cycle_count.

        Called by the actuation layer after a successful write. The
        cycle bump is **suppressed when the new state matches the
        currently-cached state** — mechanical relays only wear on
        actual transitions, so a redundant write (e.g. enter_recovery
        re-applying an already-engaged strap via apply_pre_power) must
        not inflate the wear metric.
        """
        if bump_cycle_count:
            # Only bump when last_state actually changes. SQLite's
            # CASE expression keeps this atomic in one statement so
            # there's no read-then-write race.
            #   - last_state IS NULL  → first ever drive of this channel,
            #     count it as one transition.
            #   - last_state != new   → real transition, bump.
            #   - else                → idempotent re-drive (e.g. pre_power
            #     re-asserting an already-asserted strap), don't bump.
            self.db.execute_modify(
                """
                UPDATE actuator_channels
                SET last_state = ?,
                    last_changed_at = CURRENT_TIMESTAMP,
                    cycle_count = cycle_count + CASE
                        WHEN last_state IS NULL THEN 1
                        WHEN last_state != ? THEN 1
                        ELSE 0
                    END
                WHERE id = ?
                """,
                (last_state.value, last_state.value, channel_id),
            )
        else:
            self.db.execute_modify(
                """
                UPDATE actuator_channels
                SET last_state = ?, last_changed_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (last_state.value, channel_id),
            )

    def commit_actuation(
        self,
        channel_id: int,
        last_state: ChannelState,
        binding_id: int,
        desired_state: DesiredState,
    ) -> None:
        """Atomically stamp channel last_state + binding desired_state.

        The two writes that complete a verb (channel state and binding
        intent) must land together: process kill between them would
        leave ``last_state`` updated but ``desired_state`` stale, and
        the daemon-restart safe-drive would then drive the channel
        backwards — exactly the failure mode safe-drive was meant to
        prevent. Held inside one DB transaction so a crash either
        commits both or rolls back both.
        """
        with self.db.connect() as conn:
            conn.execute(
                """
                UPDATE actuator_channels
                SET last_state = ?,
                    last_changed_at = CURRENT_TIMESTAMP,
                    cycle_count = cycle_count + CASE
                        WHEN last_state IS NULL THEN 1
                        WHEN last_state != ? THEN 1
                        ELSE 0
                    END
                WHERE id = ?
                """,
                (last_state.value, last_state.value, channel_id),
            )
            conn.execute(
                "UPDATE bindings SET desired_state = ? WHERE id = ?",
                (desired_state.value, binding_id),
            )

    # --- Binding Operations ---

    def create_binding(
        self,
        sbc_id: int,
        purpose: str,
        actuator_channel_id: int,
        *,
        shape_mode: ShapeMode,
        shape_active: ChannelState,
        momentary_pulse_ms: Optional[int] = None,
        sample_phase: SamplePhase = SamplePhase.NONE,
        notes: Optional[str] = None,
    ) -> Binding:
        if sample_phase is SamplePhase.POST_POWER:
            raise ValueError(POST_POWER_REFUSED)
        binding_id = self.db.execute_insert(
            """
            INSERT INTO bindings
              (sbc_id, purpose, actuator_channel_id,
               shape_mode, shape_active,
               momentary_pulse_ms, sample_phase, notes)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                sbc_id,
                purpose,
                actuator_channel_id,
                shape_mode.value,
                shape_active.value,
                momentary_pulse_ms,
                sample_phase.value,
                notes,
            ),
        )
        sbc = self.get_sbc(sbc_id)
        sbc_name = sbc.name if sbc else None
        self._audit_log(
            "create",
            "binding",
            binding_id,
            f"{sbc_name}:{purpose}" if sbc_name else purpose,
            f"Bound {purpose!r} on {sbc_name!r} → channel id {actuator_channel_id}",
        )
        result = self.get_binding(binding_id)
        if result is None:
            raise RuntimeError(f"Failed to retrieve binding {binding_id}")
        return result

    def get_binding(self, binding_id: int) -> Optional[Binding]:
        row = self.db.execute_one(
            """
            SELECT b.*, s.name AS sbc_name,
                   a.name AS actuator_name, c.channel_index AS channel_index
            FROM bindings b
            LEFT JOIN sbcs s ON s.id = b.sbc_id
            LEFT JOIN actuator_channels c ON c.id = b.actuator_channel_id
            LEFT JOIN actuators a ON a.id = c.actuator_id
            WHERE b.id = ?
            """,
            (binding_id,),
        )
        return Binding.from_row(row) if row else None

    def get_binding_by_target(self, sbc_id: int, purpose: str) -> Optional[Binding]:
        row = self.db.execute_one(
            """
            SELECT b.*, s.name AS sbc_name,
                   a.name AS actuator_name, c.channel_index AS channel_index
            FROM bindings b
            LEFT JOIN sbcs s ON s.id = b.sbc_id
            LEFT JOIN actuator_channels c ON c.id = b.actuator_channel_id
            LEFT JOIN actuators a ON a.id = c.actuator_id
            WHERE b.sbc_id = ? AND b.purpose = ?
            """,
            (sbc_id, purpose),
        )
        return Binding.from_row(row) if row else None

    def list_bindings(
        self,
        sbc_id: Optional[int] = None,
        channel_ids: Optional[Iterable[int]] = None,
    ) -> list[Binding]:
        sql = (
            "SELECT b.*, s.name AS sbc_name,"
            " a.name AS actuator_name, c.channel_index AS channel_index"
            " FROM bindings b"
            " LEFT JOIN sbcs s ON s.id = b.sbc_id"
            " LEFT JOIN actuator_channels c ON c.id = b.actuator_channel_id"
            " LEFT JOIN actuators a ON a.id = c.actuator_id"
        )
        where: list[str] = []
        params: list = []
        if sbc_id is not None:
            where.append("b.sbc_id = ?")
            params.append(sbc_id)
        if channel_ids is not None:
            ids = list(channel_ids)
            if not ids:
                return []
            where.append(f"b.actuator_channel_id IN ({','.join('?' * len(ids))})")
            params.extend(ids)
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY s.name, b.purpose"
        return [Binding.from_row(r) for r in self.db.execute(sql, tuple(params))]

    def delete_binding(self, binding_id: int) -> bool:
        binding = self.get_binding(binding_id)
        if not binding:
            return False
        count = self.db.execute_modify(
            "DELETE FROM bindings WHERE id = ?", (binding_id,)
        )
        if count > 0:
            label = (
                f"{binding.sbc_name}:{binding.purpose}"
                if binding.sbc_name
                else binding.purpose
            )
            self._audit_log(
                "delete",
                "binding",
                binding_id,
                label,
                f"Removed binding {label}",
                sbc_id=binding.sbc_id,
            )
            return True
        return False

    def update_binding_desired_state(
        self, binding_id: int, desired: DesiredState
    ) -> None:
        self.db.execute_modify(
            "UPDATE bindings SET desired_state = ? WHERE id = ?",
            (desired.value, binding_id),
        )

    # --- Audit Log ---

    def _audit_log(
        self,
        action: str,
        entity_type: str,
        entity_id: Optional[int],
        entity_name: Optional[str],
        details: str,
        result: str = "ok",
        sbc_id: Optional[int] = None,
    ) -> None:
        """Log an action to the activity stream.

        Thin wrapper over `labctl.core.audit.emit()` that preserves the
        legacy positional-string-details calling convention used across
        the manager. `actor`, `source` and `agent` are pulled from the
        audit contextvars. `sbc_id` is the board a row about something
        else (a plug, a port, a binding) is about: custody finds it by
        that, whatever the board is called later (#96).
        """
        recorded: dict = {"message": details} if details else {}
        if sbc_id is not None:
            recorded["sbc_id"] = sbc_id
        audit.emit(
            self.db,
            action=action,
            entity_type=entity_type,
            entity_id=entity_id,
            entity_name=entity_name,
            result=result,
            details=recorded or None,
        )


def get_manager(
    db_path: Path,
    *,
    timeout_seconds: float = DEFAULT_DB_TIMEOUT,
    base_tcp_port: int = 4000,
) -> ResourceManager:
    """
    Get a resource manager instance.

    Args:
        db_path: Path to database file.
        timeout_seconds: SQLite busy-wait passed to the underlying
            ``Database`` (default matches Database default).
        base_tcp_port: Lowest auto-assigned TCP port (``serial.base_tcp_port``).

    Returns:
        Initialized ResourceManager instance.
    """
    db = get_database(db_path, timeout_seconds=timeout_seconds)
    return ResourceManager(db, base_tcp_port=base_tcp_port)
