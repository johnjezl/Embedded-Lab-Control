"""
Database management for lab controller.

Provides SQLite connection management, schema initialization, and migrations.

Concurrency notes
=================
labctl is multi-process by design (CLI, monitor daemon, MCP server, web app,
batch jobs all share one SQLite file). To keep concurrent readers and
writers from blocking each other:

* **WAL journal mode** is applied on first ``initialize()``. WAL is
  persisted in the database file header, so any process opening the
  file inherits it. With WAL, readers never block writers and vice
  versa — only writer-vs-writer is serialized, and labctl writes are
  all single-statement (sub-ms) or short transactions.
* **Per-connection busy_timeout** (default 10s, config-driven via
  ``database.timeout_seconds``) backstops the narrow windows where
  WAL still serializes — schema migrations and WAL checkpoints.
* **``synchronous=NORMAL``** trades a few-second worst-case write loss
  on power failure for substantially faster commits. Safe with WAL.
* **``initialize()`` is cached per-process** so short-lived CLI
  invocations don't repeatedly re-probe ``sqlite_master``.
"""

import contextvars
import logging
import os
import site
import sqlite3
import sysconfig
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Generator, Optional

logger = logging.getLogger(__name__)

# Current schema version
SCHEMA_VERSION = 20


class DatabaseRefusedError(RuntimeError):
    """labctl won't use this database as it is (the front ends report the
    message, without a traceback)."""


class SchemaTooNewError(DatabaseRefusedError):
    """The database was migrated by a newer labctl than this one."""


class DevMigrationRefusedError(DatabaseRefusedError):
    """Development code won't change this database's schema (#112, D020)."""


# Directories (os.pathsep-separated) whose databases development code may
# migrate (#112, D020). tests/conftest.py and scripts/dev-scratch.sh set it.
ALLOW_DEV_MIGRATION_ENV = "LABCTL_ALLOW_DEV_MIGRATION"


def _site_package_dirs() -> list[Path]:
    """Where the running interpreter installs packages: its purelib and
    platlib, the system site-packages, and the user site-packages when
    that is enabled."""
    paths = sysconfig.get_paths()
    dirs = [paths.get("purelib"), paths.get("platlib")]
    # The system site-packages too (a venv with system site packages, a
    # distribution's dist-packages); not every Python's site has this.
    dirs += getattr(site, "getsitepackages", lambda: [])()
    if site.ENABLE_USER_SITE:
        dirs.append(site.getusersitepackages())
    return [Path(d).resolve() for d in dirs if d]


def is_development_code(package_dir: Optional[Path] = None) -> bool:
    """True when labctl runs from a source tree, not an installed package.

    "Installed" means labctl's package directory (resolved) is inside one
    of the interpreter's site-packages directories: a normal ``pip
    install``, including the production venv update.sh builds from a
    checkout. ``PYTHONPATH=src`` and editable installs import the package
    from the source tree, which is development code (#112, D020).
    """
    if package_dir is None:
        import labctl

        package_dir = Path(labctl.__file__).parent
    package_dir = package_dir.resolve()
    return not any(package_dir.is_relative_to(d) for d in _site_package_dirs())


def _dev_migration_allowed(db_path: Path) -> bool:
    """Whether development code may change the schema of ``db_path``.

    Only if the database file (symlinks resolved) is inside one of the
    absolute directories listed in LABCTL_ALLOW_DEV_MIGRATION and has no
    other hard link (a link inside an allowed directory to a database
    outside it is refused, as a symlink is). Relative entries and the
    filesystem root are ignored: there is no "allow everything" value.
    """
    value = os.environ.get(ALLOW_DEV_MIGRATION_ENV, "")
    try:
        target = db_path.resolve(strict=True)
        if target.stat().st_nlink != 1:
            return False
    except OSError:
        return False
    for entry in value.split(os.pathsep):
        if not entry or not os.path.isabs(entry):
            continue
        allowed = Path(entry).resolve()
        if allowed == Path(allowed.anchor):
            continue
        if target.is_relative_to(allowed):
            return True
    return False


# Default SQLite busy-timeout when the Database is constructed without an
# explicit value (e.g. tests, direct callers). Matches Config.database
# default; raise only if a migration on a contended DB is timing out.
DEFAULT_TIMEOUT_SECONDS = 10.0

# Power readings (v17, #94 part 2): the samples the monitor daemon's power
# poller stores, the watches that raise an outlet's sampling rate, and the
# poller's heartbeat (one row), which tells "no samples" from "no poller".
# One statement per entry: the v17 migration runs them one by one.
POWER_SAMPLES_DDL = (
    """CREATE TABLE IF NOT EXISTS power_samples (
    id INTEGER PRIMARY KEY,
    sbc_id INTEGER NOT NULL,
    measured_at TIMESTAMP NOT NULL,  -- UTC, when the read completed
    watts REAL NOT NULL,
    volts REAL,
    amps REAL,
    outlet_on INTEGER,  -- 1, 0, or NULL when the device didn't say
    FOREIGN KEY (sbc_id) REFERENCES sbcs(id) ON DELETE CASCADE
)""",
    "CREATE INDEX IF NOT EXISTS idx_power_samples_sbc_time"
    " ON power_samples(sbc_id, measured_at)",
    "CREATE INDEX IF NOT EXISTS idx_power_samples_time"
    " ON power_samples(measured_at)",
    """CREATE TABLE IF NOT EXISTS power_watches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sbc_id INTEGER NOT NULL,
    requested_by TEXT,  -- the actor that asked (activity attribution)
    started_at TIMESTAMP NOT NULL,
    expires_at TIMESTAMP NOT NULL,  -- set to the stop time when stopped
    FOREIGN KEY (sbc_id) REFERENCES sbcs(id) ON DELETE CASCADE
)""",
    "CREATE INDEX IF NOT EXISTS idx_power_watches_expiry"
    " ON power_watches(expires_at)",
    """CREATE TABLE IF NOT EXISTS power_poller (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    instance TEXT NOT NULL,  -- the poller's random id (pids repeat across hosts)
    pid INTEGER,
    hostname TEXT,
    started_at TIMESTAMP NOT NULL,
    heartbeat_at TIMESTAMP NOT NULL,
    status_json TEXT  -- per-strip state, for diagnostics
)""",
)

# Custody, Phase 2 (v18, #86).
#
# - custody_changes: what a holder declared it changed on a board during
#   its claim (#84 §4, ``record_change``), append-only. A row belongs to
#   its claim and is deleted with it (ON DELETE CASCADE; the connection
#   enables foreign keys), so changes are kept exactly as long as the
#   claim they were declared under (D016's retention).
# - sbcs.custody_ack_required: the per-board opt-in (#84 §7) to refuse a
#   claim after a release that said ``functional: no`` unless the caller
#   acknowledges it. 0 (off) by default, so existing boards keep Phase 1's
#   behaviour.
#
# The category CHECK is labctl.core.models.ChangeCategory; a test checks
# that they agree. One statement per entry: the v18 migration runs them
# one by one.
CUSTODY_CHANGES_DDL = (
    """CREATE TABLE IF NOT EXISTS custody_changes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    claim_id INTEGER NOT NULL,
    category TEXT NOT NULL
        CHECK(category IN ('software','boot','storage','firmware','config',
                           'hardware','other')),
    description TEXT NOT NULL,
    revert_hint TEXT,
    actor TEXT,  -- the activity-log actor that declared it
    recorded_at TIMESTAMP NOT NULL,  -- UTC, to the microsecond
    FOREIGN KEY (claim_id) REFERENCES claims(id) ON DELETE CASCADE
)""",
    "CREATE INDEX IF NOT EXISTS idx_custody_changes_claim"
    " ON custody_changes(claim_id, id)",
)
#: The column v18 adds to sbcs (name, declaration).
CUSTODY_ACK_COLUMN = (
    "custody_ack_required",
    "INTEGER NOT NULL DEFAULT 0 CHECK(custody_ack_required IN (0, 1))",
)

# The cycle delay between a separate power-off and power-on (v19, #141,
# D027). One row per plug outlet labctl has switched, keyed as
# labctl.core.manager.outlet_key compares outlets (the address trimmed and
# case-folded, a missing index as 1), so boards sharing an outlet share
# its row. ``off_at`` is the last power-off labctl sent that switched, or
# may have switched, the outlet; ``on_at`` the last power-on it confirmed.
# A power-on waits out the cycle delay while ``off_at`` is the later of
# the two. Wall-clock UTC times, to the microsecond, so the wait survives
# a restart of labctl. Rows are tiny and outlive a plug's removal on
# purpose: an outlet just switched off still needs its rest.
OUTLET_SWITCHES_DDL = (
    """CREATE TABLE IF NOT EXISTS outlet_switches (
    plug_type TEXT NOT NULL,
    address TEXT NOT NULL,  -- outlet_key form: trimmed, case-folded
    plug_index INTEGER NOT NULL,
    off_at TIMESTAMP,  -- UTC: the last power-off sent (switched or may have)
    off_for REAL,  -- seconds that off asked the outlet to stay off (a cycle's
                   -- delay); NULL for a plain power-off
    on_at TIMESTAMP,  -- UTC: the last power-on confirmed
    PRIMARY KEY (plug_type, address, plug_index)
)""",
)

# The USB port a board's recovery cable is in (v20, #72, D038), and the
# VID:PID its recovery device has (NULL: any NVIDIA one). Both NULL on
# every existing board. A port is one board's: two with the same one
# couldn't be told apart (NULLs don't collide).
RECOVERY_USB_COLUMNS = ("recovery_usb_path TEXT", "recovery_usb_vid_pid TEXT")
RECOVERY_USB_INDEX = (
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_sbcs_recovery_usb_path"
    " ON sbcs(recovery_usb_path)"
)

# SQL statements for schema creation
SCHEMA_SQL = """
-- Schema version tracking
CREATE TABLE IF NOT EXISTS schema_version (
    version INTEGER PRIMARY KEY,
    applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- SBC (Single Board Computer) records
CREATE TABLE IF NOT EXISTS sbcs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT UNIQUE NOT NULL,
    project TEXT,
    description TEXT,
    ssh_user TEXT DEFAULT 'root',
    status TEXT DEFAULT 'unknown',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    -- Cached power observation written by the monitor daemon every cycle.
    -- Read by `labctl status --fast` to avoid live network probes.
    last_power_state TEXT,         -- on | off | unknown
    last_power_at TIMESTAMP,       -- when the daemon last observed power
    -- Per-SBC power-cycle off→on delay. Used as both the default when
    -- --delay is omitted and the floor when --delay is passed (the CLI
    -- raises smaller values to this with a warning).
    power_cycle_delay_seconds REAL,
    -- Custody (v18, #84 §7): refuse a claim after a "functional: no"
    -- release unless the caller acknowledges it. Off by default.
    custody_ack_required INTEGER NOT NULL DEFAULT 0
        CHECK(custody_ack_required IN (0, 1)),
    -- USB recovery (v20, #72): the sysfs port path of the recovery cable
    -- ('1-5'), and a VID:PID filter (NULL: 0955:*).
    recovery_usb_path TEXT,
    recovery_usb_vid_pid TEXT
);

-- Registered USB-serial adapters
CREATE TABLE IF NOT EXISTS serial_devices (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT UNIQUE NOT NULL,
    usb_path TEXT UNIQUE NOT NULL,
    vendor TEXT,
    model TEXT,
    serial_number TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- Serial port assignments
CREATE TABLE IF NOT EXISTS serial_ports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sbc_id INTEGER NOT NULL,
    port_type TEXT NOT NULL,  -- console, jtag, debug
    device_path TEXT NOT NULL,  -- /dev/lab/sbc1-console
    tcp_port INTEGER,
    baud_rate INTEGER DEFAULT 115200,
    alias TEXT,  -- human-friendly name for this assignment
    serial_device_id INTEGER,  -- FK to serial_devices
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (sbc_id) REFERENCES sbcs(id) ON DELETE CASCADE,
    FOREIGN KEY (serial_device_id) REFERENCES serial_devices(id) ON DELETE SET NULL,
    UNIQUE (sbc_id, port_type)
);

-- Network addresses
CREATE TABLE IF NOT EXISTS network_addresses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sbc_id INTEGER NOT NULL,
    address_type TEXT NOT NULL,  -- ethernet, wifi
    ip_address TEXT NOT NULL,
    mac_address TEXT,
    hostname TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (sbc_id) REFERENCES sbcs(id) ON DELETE CASCADE,
    UNIQUE (sbc_id, address_type)
);

-- Power plug assignments
CREATE TABLE IF NOT EXISTS power_plugs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sbc_id INTEGER UNIQUE NOT NULL,
    plug_type TEXT NOT NULL,  -- tasmota, kasa, shelly
    address TEXT NOT NULL,  -- IP or hostname
    plug_index INTEGER DEFAULT 1,  -- For multi-outlet strips
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (sbc_id) REFERENCES sbcs(id) ON DELETE CASCADE
);

-- SDWire (SD card multiplexer) devices
CREATE TABLE IF NOT EXISTS sdwire_devices (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT UNIQUE NOT NULL,
    serial_number TEXT UNIQUE NOT NULL,
    device_type TEXT NOT NULL DEFAULT 'sdwirec',  -- sdwire, sdwirec, sdwire3
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- SDWire assignments to SBCs
CREATE TABLE IF NOT EXISTS sdwire_assignments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sbc_id INTEGER UNIQUE NOT NULL,
    sdwire_device_id INTEGER NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (sbc_id) REFERENCES sbcs(id) ON DELETE CASCADE,
    FOREIGN KEY (sdwire_device_id) REFERENCES sdwire_devices(id) ON DELETE CASCADE
);

-- Status history log
CREATE TABLE IF NOT EXISTS status_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sbc_id INTEGER NOT NULL,
    status TEXT NOT NULL,
    details TEXT,
    logged_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (sbc_id) REFERENCES sbcs(id) ON DELETE CASCADE
);

-- Audit log / activity stream — records every state-changing action
-- across CLI, MCP, web API, and the monitor daemon.
CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    action TEXT NOT NULL,  -- create, update, delete, power_on, power_off, etc.
    entity_type TEXT NOT NULL,  -- sbc, serial_port, power_plug, etc.
    entity_id INTEGER,
    entity_name TEXT,
    details TEXT,
    logged_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    actor TEXT NOT NULL DEFAULT 'internal',     -- e.g. "cli:john", "mcp-stdio:12345-..."
    source TEXT NOT NULL DEFAULT 'internal',    -- cli | mcp | api | web | daemon | internal
    result TEXT NOT NULL DEFAULT 'ok',          -- ok | error | forbidden | interrupted
    claim_id INTEGER REFERENCES claims(id),
    agent TEXT                                  -- MCP agent name, NULL elsewhere
);

-- Hardware claims (exclusive access coordination)
CREATE TABLE IF NOT EXISTS claims (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sbc_id INTEGER NOT NULL,
    agent_name TEXT NOT NULL,
    session_id TEXT NOT NULL,
    session_kind TEXT NOT NULL,  -- mcp-stdio, mcp-http, cli, web
    owner TEXT,  -- authenticated labctl username (MCP HTTP, REST, web), else NULL
    -- fixed: lasts its duration unless renewed or used; session: kept alive
    -- while its MCP session lasts (duration = claims.session_timeout_minutes)
    hold TEXT NOT NULL DEFAULT 'fixed',
    reason TEXT NOT NULL,
    context_json TEXT,
    acquired_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    duration_seconds INTEGER NOT NULL,
    last_activity TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    expires_at TIMESTAMP NOT NULL,  -- materialized = last_activity + duration_seconds
    renewal_count INTEGER NOT NULL DEFAULT 0,
    released_at TIMESTAMP,
    release_reason TEXT,  -- released, expired, force-released, session-lost
    released_by TEXT,
    -- Custody (v16, #84): the holder's self-asserted identity, used only to
    -- tell it what happened since its last claim (never for claim rights)
    custody_id TEXT,
    -- Release statement (release_reason 'released' only)
    release_summary TEXT,                -- <= 2048 UTF-8 bytes
    release_functional_state TEXT,       -- <= 1024 UTF-8 bytes
    release_functional TEXT
        CHECK(release_functional IN ('yes','no','unknown')
              OR release_functional IS NULL),
    release_fingerprint TEXT,            -- JSON object, string -> string
    release_observed TEXT,               -- JSON: what labctl knew at release
    FOREIGN KEY (sbc_id) REFERENCES sbcs(id) ON DELETE CASCADE
);

-- Actuators (USB relays and similar single-bit hardware resources)
CREATE TABLE IF NOT EXISTS actuators (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT UNIQUE NOT NULL,
    kind TEXT NOT NULL DEFAULT 'relay',         -- relay | gpio | …
    driver TEXT NOT NULL,                       -- lcus1_serial | numato_acm | …
    device_path TEXT,                           -- /dev/lab/relay-rack1-a
    vid TEXT,                                   -- USB vendor id (hex string)
    pid TEXT,                                   -- USB product id (hex string)
    serial_no TEXT,                             -- USB serial number (when present)
    last_probe_at TIMESTAMP,                    -- last health-probe timestamp
    last_probe_result TEXT,                     -- ok | unreachable | …
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- Channels (outlets) on an actuator
CREATE TABLE IF NOT EXISTS actuator_channels (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    actuator_id INTEGER NOT NULL,
    channel_index INTEGER NOT NULL,             -- 1-based
    label TEXT,
    default_state TEXT NOT NULL DEFAULT 'open'
        CHECK(default_state IN ('open','closed')),
    last_state TEXT
        CHECK(last_state IN ('open','closed') OR last_state IS NULL),
    last_changed_at TIMESTAMP,
    cycle_count INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (actuator_id) REFERENCES actuators(id) ON DELETE CASCADE,
    UNIQUE (actuator_id, channel_index)
);

-- Bindings: (SBC, purpose) → actuator_channel
CREATE TABLE IF NOT EXISTS bindings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sbc_id INTEGER NOT NULL,
    purpose TEXT NOT NULL,                      -- recovery_mode | boot_select | …
    actuator_channel_id INTEGER NOT NULL,
    shape_mode TEXT NOT NULL
        CHECK(shape_mode IN ('latch','momentary')),
    shape_active TEXT NOT NULL
        CHECK(shape_active IN ('closed','open')),
    momentary_pulse_ms INTEGER,
    sample_phase TEXT NOT NULL DEFAULT 'none'
        CHECK(sample_phase IN ('pre_power','post_power','none')),
    desired_state TEXT NOT NULL DEFAULT 'released'
        CHECK(desired_state IN ('asserted','released','following_power')),
    notes TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (sbc_id) REFERENCES sbcs(id) ON DELETE CASCADE,
    FOREIGN KEY (actuator_channel_id)
        REFERENCES actuator_channels(id) ON DELETE CASCADE,
    UNIQUE (sbc_id, purpose),
    UNIQUE (actuator_channel_id)
);

-- Release requests (polite nudges without forced eviction)
CREATE TABLE IF NOT EXISTS claim_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    claim_id INTEGER NOT NULL,
    requested_by TEXT NOT NULL,
    reason TEXT NOT NULL,
    requested_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    acknowledged INTEGER NOT NULL DEFAULT 0,  -- SQLite boolean
    FOREIGN KEY (claim_id) REFERENCES claims(id) ON DELETE CASCADE
);

-- Images uploaded over MCP HTTP (mcp.upload_dir): who uploaded each one,
-- so agents can replace or delete only their own (D014). file_id
-- (device:inode:mtime_ns:size) ties a row to the file it describes.
CREATE TABLE IF NOT EXISTS images (
    name TEXT PRIMARY KEY,
    uploaded_by TEXT,
    size INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    file_id TEXT,
    uploaded_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- Indexes for common queries
CREATE INDEX IF NOT EXISTS idx_sbcs_project ON sbcs(project);
CREATE INDEX IF NOT EXISTS idx_sbcs_status ON sbcs(status);
CREATE UNIQUE INDEX IF NOT EXISTS idx_sbcs_recovery_usb_path
    ON sbcs(recovery_usb_path);
CREATE INDEX IF NOT EXISTS idx_serial_devices_usb_path ON serial_devices(usb_path);
CREATE INDEX IF NOT EXISTS idx_serial_ports_sbc ON serial_ports(sbc_id);
CREATE INDEX IF NOT EXISTS idx_serial_ports_device ON serial_ports(device_path);
CREATE UNIQUE INDEX IF NOT EXISTS idx_serial_ports_alias ON serial_ports(alias) WHERE alias IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_sdwire_assignments_sbc ON sdwire_assignments(sbc_id);
CREATE INDEX IF NOT EXISTS idx_status_log_sbc ON status_log(sbc_id);
CREATE INDEX IF NOT EXISTS idx_status_log_logged_at ON status_log(logged_at);
CREATE INDEX IF NOT EXISTS idx_audit_log_entity ON audit_log(entity_type, entity_id);
CREATE INDEX IF NOT EXISTS idx_audit_log_entity_time
    ON audit_log(entity_type, entity_id, logged_at);
CREATE INDEX IF NOT EXISTS idx_audit_log_entity_name_time
    ON audit_log(entity_type, entity_name, logged_at);
CREATE INDEX IF NOT EXISTS idx_audit_log_logged_at ON audit_log(logged_at DESC);
CREATE INDEX IF NOT EXISTS idx_audit_log_actor ON audit_log(actor, logged_at DESC);
CREATE INDEX IF NOT EXISTS idx_audit_log_source ON audit_log(source, logged_at DESC);
CREATE INDEX IF NOT EXISTS idx_audit_log_agent ON audit_log(agent, logged_at DESC);

-- At most one active claim per SBC (partial unique index)
CREATE UNIQUE INDEX IF NOT EXISTS idx_claims_active_sbc
    ON claims(sbc_id) WHERE released_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_claims_session
    ON claims(session_id) WHERE released_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_claims_agent
    ON claims(agent_name) WHERE released_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_claims_expiry
    ON claims(expires_at) WHERE released_at IS NULL;
-- A holder's claims, active or not, and each board's latest (v15, #73)
CREATE INDEX IF NOT EXISTS idx_claims_holder_session ON claims(session_id);
CREATE INDEX IF NOT EXISTS idx_claims_holder_owner
    ON claims(owner) WHERE owner IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_claims_sbc_latest ON claims(sbc_id, id);
-- A board's claims by custody identity (v16, #84)
CREATE INDEX IF NOT EXISTS idx_claims_custody ON claims(sbc_id, custody_id);
CREATE INDEX IF NOT EXISTS idx_claim_requests_claim
    ON claim_requests(claim_id);
CREATE INDEX IF NOT EXISTS idx_actuator_channels_actuator
    ON actuator_channels(actuator_id);
CREATE INDEX IF NOT EXISTS idx_bindings_sbc ON bindings(sbc_id);
CREATE INDEX IF NOT EXISTS idx_bindings_actuator_channel
    ON bindings(actuator_channel_id);
"""  # noqa: E501
SCHEMA_SQL += "".join(
    f"{statement};\n"
    for statement in (*POWER_SAMPLES_DDL, *CUSTODY_CHANGES_DDL, *OUTLET_SWITCHES_DDL)
)


class Database:
    """SQLite database manager for lab controller."""

    def __init__(
        self,
        db_path: Path,
        *,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    ):
        """
        Initialize database manager.

        Args:
            db_path: Path to SQLite database file.
            timeout_seconds: SQLite busy-wait used when another process
                holds an incompatible lock. Defaults to 10s; usually
                wired from ``Config.database.timeout_seconds``.
        """
        self.db_path = db_path
        self.timeout_seconds = timeout_seconds
        # Cache: only run the migration-probe block once per process per
        # Database instance. Short-lived CLI invocations still pay one
        # initialize(); long-lived processes (daemon, MCP, web) pay it
        # exactly once total. Reset by tests via _reset_initialized().
        self._initialized = False
        # RLock (not Lock) so a future migration or test helper that
        # happens to call back into initialize() while holding the lock
        # doesn't self-deadlock. Nothing in the current codebase does
        # this, but Lock made it a sharp edge.
        self._init_lock = threading.RLock()
        # The connection of the read snapshot open in the current context
        # (snapshot()). A ContextVar, not a thread-local: each thread, and
        # each asyncio task, has its own context, so a snapshot held across
        # an await doesn't capture another task's queries.
        self._snapshot: contextvars.ContextVar[Optional[sqlite3.Connection]] = (
            contextvars.ContextVar(f"labctl_db_snapshot_{id(self)}", default=None)
        )

    def initialize(self) -> None:
        """Initialize database schema if needed.

        Idempotent across calls within a single process: the first call
        runs the WAL/synchronous pragmas and the migration probe; every
        subsequent call is a near-no-op (only the cache flag is read
        under a lock). Multiple Python processes still each call this
        once on first DB access — which is fine because the pragmas are
        idempotent and the migration probe early-exits when current.
        """
        with self._init_lock:
            if self._initialized:
                return

            # Ensure directory exists
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            # Only a file with content can hold a schema to protect, so only
            # then is the read-only check worth a connection (connect()
            # creates an empty file for a new database).
            try:
                existed = self.db_path.stat().st_size > 0
            except OSError:
                existed = False

            if existed:
                # Check first on a read-only connection, which can't write
                # anything to the database or its WAL (not even the
                # checkpoint a last read-write connection does on close),
                # so a refused database stays as it was (#112). If it can't
                # be opened read-only, the read-write probe below decides.
                try:
                    uri = self.db_path.absolute().as_uri() + "?mode=ro"
                    ro = sqlite3.connect(uri, uri=True, timeout=self.timeout_seconds)
                    try:
                        self._check_schema(ro)
                    finally:
                        ro.close()
                except sqlite3.OperationalError:
                    pass

            with self.connect() as conn:
                # Probe the schema before anything writes to the file (the
                # WAL pragma rewrites a rollback-mode header).
                has_version_table, current_version = self._check_schema(conn)
                self._apply_persistent_pragmas(conn)
                if not has_version_table:
                    # Fresh database - apply full schema.
                    # OR IGNORE on the version insert defends against the
                    # rare cross-process race where two fresh-DB
                    # initialize() calls interleave between the
                    # sqlite_master probe and the INSERT — both see no
                    # schema_version table, both run SCHEMA_SQL (idempotent
                    # via IF NOT EXISTS), then the second INSERT would
                    # otherwise fail with a PRIMARY KEY conflict.
                    _executescript_atomic(conn, SCHEMA_SQL)
                    conn.execute(
                        "INSERT OR IGNORE INTO schema_version (version) " "VALUES (?)",
                        (SCHEMA_VERSION,),
                    )
                elif current_version < SCHEMA_VERSION:
                    self._apply_migrations(conn, current_version)

            self._initialized = True

    def _check_schema(self, conn: sqlite3.Connection) -> tuple[bool, Optional[int]]:
        """Read the schema version and refuse what this code must not do:
        use a newer schema, or (as development code) change the schema of
        an existing database (#112). Returns (has schema_version table,
        stored version or None)."""
        query = (
            "SELECT name FROM sqlite_master "
            "WHERE type='table' AND name='schema_version'"
        )
        if conn.execute(query).fetchone() is None:
            # No labctl schema. Creating it changes an existing database
            # only if the file already holds SQLite objects: one with an
            # empty sqlite_master (just a header: another process's first
            # run between its WAL pragma and its schema, or one interrupted
            # there) is a new database.
            if conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone():
                self._check_dev_migration("no labctl schema")
            return False, None
        current_version = (
            conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] or 0
        )
        if current_version > SCHEMA_VERSION:
            # A newer labctl migrated it (e.g. v14 rewrote times as UTC):
            # this older code would misread and mis-write it, so it must
            # not use it.
            raise SchemaTooNewError(
                f"database {self.db_path} is schema "
                f"v{current_version}, newer than this labctl "
                f"(v{SCHEMA_VERSION}); upgrade labctl"
            )
        if current_version < SCHEMA_VERSION:
            self._check_dev_migration(f"v{current_version}")
        return True, current_version

    def _check_dev_migration(self, found: str) -> None:
        """Refuse a schema change on this existing database from development
        code, unless LABCTL_ALLOW_DEV_MIGRATION lists its directory (#112,
        D020): a source checkout run without a scratch config once migrated
        the production database and took labctl down."""
        if not is_development_code() or _dev_migration_allowed(self.db_path):
            return
        raise DevMigrationRefusedError(
            f"refusing to upgrade database {self.db_path} ({found}) to schema "
            f"v{SCHEMA_VERSION}: this labctl runs from a source tree, not an "
            f"installed package (PYTHONPATH or pip install -e). If this is a "
            f"scratch database, set {ALLOW_DEV_MIGRATION_ENV} to its directory "
            f"(scripts/dev-scratch.sh does). For a database you keep, install "
            f"labctl normally (pip install ., not -e) or list its directory "
            f"deliberately; never do that for a lab's production database from "
            f"a development checkout"
        )

    def _apply_persistent_pragmas(self, conn: sqlite3.Connection) -> None:
        """Switch the database to WAL journal mode.

        ``journal_mode=WAL`` is persisted in the database file header,
        so any subsequent process that opens the file inherits it.
        Running it every ``initialize()`` is cheap and ensures a
        freshly-restored rollback-mode backup gets upgraded back to WAL
        on next start. ``synchronous`` is per-connection and set in
        ``connect()`` instead.
        """
        try:
            mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]
            if mode.lower() != "wal":
                # Read-only filesystem or otherwise unable to switch —
                # warn but keep going. Lock contention will fall back to
                # the connect()-level busy_timeout backstop.
                logger.warning(
                    "DB %s: requested journal_mode=WAL but got %r — "
                    "concurrent readers/writers may block each other.",
                    self.db_path,
                    mode,
                )
        except sqlite3.OperationalError as e:
            logger.warning("DB %s: pragma setup failed: %s", self.db_path, e)

    def _reset_initialized(self) -> None:
        """Test-only: force the next initialize() to re-run."""
        with self._init_lock:
            self._initialized = False

    def _apply_migrations(self, conn: sqlite3.Connection, from_version: int) -> None:
        """Apply database migrations."""
        if from_version < 2:
            # v2: Add serial_devices table, add alias/serial_device_id to serial_ports
            _executescript_atomic(
                conn,
                """
                CREATE TABLE IF NOT EXISTS serial_devices (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT UNIQUE NOT NULL,
                    usb_path TEXT UNIQUE NOT NULL,
                    vendor TEXT,
                    model TEXT,
                    serial_number TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
                CREATE INDEX IF NOT EXISTS idx_serial_devices_usb_path
                    ON serial_devices(usb_path);
            """,
            )
            # ALTER TABLE cannot add FK constraints in SQLite, but the column works fine
            try:
                conn.execute("ALTER TABLE serial_ports ADD COLUMN alias TEXT")
            except sqlite3.OperationalError:
                pass  # Column already exists
            try:
                conn.execute(
                    "ALTER TABLE serial_ports ADD COLUMN serial_device_id INTEGER"
                )
            except sqlite3.OperationalError:
                pass  # Column already exists
            try:
                conn.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS idx_serial_ports_alias "
                    "ON serial_ports(alias) WHERE alias IS NOT NULL"
                )
            except sqlite3.OperationalError:
                pass  # Index already exists

        if from_version < 3:
            # v3: Add SDWire device and assignment tables
            _executescript_atomic(
                conn,
                """
                CREATE TABLE IF NOT EXISTS sdwire_devices (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT UNIQUE NOT NULL,
                    serial_number TEXT UNIQUE NOT NULL,
                    device_type TEXT NOT NULL DEFAULT 'sdwirec',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS sdwire_assignments (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    sbc_id INTEGER UNIQUE NOT NULL,
                    sdwire_device_id INTEGER NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (sbc_id) REFERENCES sbcs(id) ON DELETE CASCADE,
                    FOREIGN KEY (sdwire_device_id) REFERENCES sdwire_devices(id)
                        ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_sdwire_assignments_sbc
                    ON sdwire_assignments(sbc_id);
            """,
            )

        if from_version < 4:
            # v4: Hardware claims (exclusive access coordination)
            _executescript_atomic(
                conn,
                """
                CREATE TABLE IF NOT EXISTS claims (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    sbc_id INTEGER NOT NULL,
                    agent_name TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    session_kind TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    context_json TEXT,
                    acquired_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    duration_seconds INTEGER NOT NULL,
                    last_activity TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    expires_at TIMESTAMP NOT NULL,
                    renewal_count INTEGER NOT NULL DEFAULT 0,
                    released_at TIMESTAMP,
                    release_reason TEXT,
                    released_by TEXT,
                    FOREIGN KEY (sbc_id) REFERENCES sbcs(id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS claim_requests (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    claim_id INTEGER NOT NULL,
                    requested_by TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    requested_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    acknowledged INTEGER NOT NULL DEFAULT 0,
                    FOREIGN KEY (claim_id) REFERENCES claims(id) ON DELETE CASCADE
                );
                CREATE UNIQUE INDEX IF NOT EXISTS idx_claims_active_sbc
                    ON claims(sbc_id) WHERE released_at IS NULL;
                CREATE INDEX IF NOT EXISTS idx_claims_session
                    ON claims(session_id) WHERE released_at IS NULL;
                CREATE INDEX IF NOT EXISTS idx_claims_agent
                    ON claims(agent_name) WHERE released_at IS NULL;
                CREATE INDEX IF NOT EXISTS idx_claims_expiry
                    ON claims(expires_at) WHERE released_at IS NULL;
                CREATE INDEX IF NOT EXISTS idx_claim_requests_claim
                    ON claim_requests(claim_id);
            """,
            )

        if from_version < 5:
            # v5: Activity stream — extend audit_log with actor/source/result/claim_id
            _executescript_atomic(
                conn,
                """
                CREATE TABLE IF NOT EXISTS audit_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    action TEXT NOT NULL,
                    entity_type TEXT NOT NULL,
                    entity_id INTEGER,
                    entity_name TEXT,
                    details TEXT,
                    logged_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    actor TEXT NOT NULL DEFAULT 'internal',
                    source TEXT NOT NULL DEFAULT 'internal',
                    result TEXT NOT NULL DEFAULT 'ok',
                    claim_id INTEGER REFERENCES claims(id)
                );
                CREATE INDEX IF NOT EXISTS idx_audit_log_entity
                    ON audit_log(entity_type, entity_id);
                """,
            )
            for column_sql in (
                "ALTER TABLE audit_log ADD COLUMN actor "
                "TEXT NOT NULL DEFAULT 'internal'",
                "ALTER TABLE audit_log ADD COLUMN source "
                "TEXT NOT NULL DEFAULT 'internal'",
                "ALTER TABLE audit_log ADD COLUMN result TEXT NOT NULL DEFAULT 'ok'",
                "ALTER TABLE audit_log ADD COLUMN claim_id "
                "INTEGER REFERENCES claims(id)",
            ):
                try:
                    conn.execute(column_sql)
                except sqlite3.OperationalError:
                    pass  # Column already exists
            _executescript_atomic(
                conn,
                """
                CREATE INDEX IF NOT EXISTS idx_audit_log_logged_at
                    ON audit_log(logged_at DESC);
                CREATE INDEX IF NOT EXISTS idx_audit_log_actor
                    ON audit_log(actor, logged_at DESC);
                CREATE INDEX IF NOT EXISTS idx_audit_log_source
                    ON audit_log(source, logged_at DESC);
                """,
            )

        if from_version < 6:
            # v6: cache the daemon's most recent power observation on each
            # SBC so `labctl status --fast` can render without live probes.
            for column_sql in (
                "ALTER TABLE sbcs ADD COLUMN last_power_state TEXT",
                "ALTER TABLE sbcs ADD COLUMN last_power_at TIMESTAMP",
            ):
                try:
                    conn.execute(column_sql)
                except sqlite3.OperationalError:
                    pass  # column already exists

        if from_version < 7:
            # v7: per-SBC power-cycle delay (used as both default and floor).
            try:
                conn.execute(
                    "ALTER TABLE sbcs ADD COLUMN power_cycle_delay_seconds REAL"
                )
            except sqlite3.OperationalError:
                pass  # column already exists

        if from_version < 8:
            # v8: actuators, actuator_channels, bindings — first-class
            # support for USB relays and per-target purpose bindings.
            _executescript_atomic(
                conn,
                """
                CREATE TABLE IF NOT EXISTS actuators (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT UNIQUE NOT NULL,
                    kind TEXT NOT NULL DEFAULT 'relay',
                    driver TEXT NOT NULL,
                    device_path TEXT,
                    vid TEXT,
                    pid TEXT,
                    serial_no TEXT,
                    last_probe_at TIMESTAMP,
                    last_probe_result TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS actuator_channels (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    actuator_id INTEGER NOT NULL,
                    channel_index INTEGER NOT NULL,
                    label TEXT,
                    default_state TEXT NOT NULL DEFAULT 'open'
                        CHECK(default_state IN ('open','closed')),
                    last_state TEXT
                        CHECK(last_state IN ('open','closed') OR last_state IS NULL),
                    last_changed_at TIMESTAMP,
                    cycle_count INTEGER NOT NULL DEFAULT 0,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (actuator_id) REFERENCES actuators(id)
                        ON DELETE CASCADE,
                    UNIQUE (actuator_id, channel_index)
                );
                CREATE TABLE IF NOT EXISTS bindings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    sbc_id INTEGER NOT NULL,
                    purpose TEXT NOT NULL,
                    actuator_channel_id INTEGER NOT NULL,
                    shape_mode TEXT NOT NULL
                        CHECK(shape_mode IN ('latch','momentary')),
                    shape_active TEXT NOT NULL
                        CHECK(shape_active IN ('closed','open')),
                    momentary_pulse_ms INTEGER,
                    sample_phase TEXT NOT NULL DEFAULT 'none'
                        CHECK(sample_phase IN ('pre_power','post_power','none')),
                    desired_state TEXT NOT NULL DEFAULT 'released'
                        CHECK(desired_state IN ('asserted','released','following_power')),
                    notes TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (sbc_id) REFERENCES sbcs(id) ON DELETE CASCADE,
                    FOREIGN KEY (actuator_channel_id)
                        REFERENCES actuator_channels(id) ON DELETE CASCADE,
                    UNIQUE (sbc_id, purpose),
                    UNIQUE (actuator_channel_id)
                );
                CREATE INDEX IF NOT EXISTS idx_actuator_channels_actuator
                    ON actuator_channels(actuator_id);
                CREATE INDEX IF NOT EXISTS idx_bindings_sbc ON bindings(sbc_id);
                CREATE INDEX IF NOT EXISTS idx_bindings_actuator_channel
                    ON bindings(actuator_channel_id);
                """,  # noqa: E501
            )

        if from_version < 9:
            # v9: claims.owner — the authenticated labctl username, so one
            # user is one claimant across MCP, REST and server restarts.
            try:
                conn.execute("ALTER TABLE claims ADD COLUMN owner TEXT")
            except sqlite3.OperationalError:
                pass  # column already exists
            # Authenticated HTTP sessions already ended in ":<username>"
            # ("mcp-stdio:<pid>-<epoch>:<user>" before v9): backfill the
            # owner of open claims so their users still hold them after
            # the upgrade restarts the server.
            cols = {r[1] for r in conn.execute("PRAGMA table_info(claims)")}
            rows = (
                conn.execute(
                    "SELECT id, session_id FROM claims"
                    " WHERE released_at IS NULL AND owner IS NULL"
                    " AND session_id LIKE 'mcp-%:%:%'"
                ).fetchall()
                if {"session_id", "released_at"} <= cols
                else []
            )
            for claim_id, session_id in rows:
                user = session_id.split(":", 2)[2]
                if user:
                    conn.execute(
                        "UPDATE claims SET owner = ? WHERE id = ?", (user, claim_id)
                    )

        if from_version < 11:
            # v10: images uploaded over MCP HTTP and who uploaded them.
            # v11: a pre-release v10, created by test runs that reached a
            # lab host's real database, had an images table without
            # file_id (uploads then failed with 500): add it. Rows recorded
            # without one count as unverified (operator-only), as a
            # mismatch would. Both steps are no-ops on a released v10.
            conn.execute("""
                CREATE TABLE IF NOT EXISTS images (
                    name TEXT PRIMARY KEY,
                    uploaded_by TEXT,
                    size INTEGER NOT NULL,
                    sha256 TEXT NOT NULL,
                    file_id TEXT,
                    uploaded_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
                """)
            try:
                conn.execute("ALTER TABLE images ADD COLUMN file_id TEXT")
            except sqlite3.OperationalError as e:
                if "duplicate column" not in str(e):
                    raise

        if from_version < 12:
            # v12: the monitor prunes status history by age
            # (health.status_retention_days). A hand-made database may
            # lack the table; there is nothing to index then.
            has_table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table'"
                " AND name = 'status_log'"
            ).fetchone()
            if has_table:
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_status_log_logged_at"
                    " ON status_log(logged_at)"
                )

        if from_version < 13:
            # v13: the MCP agent name on activity events (audit_log.agent).
            has_table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table'"
                " AND name = 'audit_log'"
            ).fetchone()
            if has_table:
                try:
                    conn.execute("ALTER TABLE audit_log ADD COLUMN agent TEXT")
                except sqlite3.OperationalError as e:
                    if "duplicate column" not in str(e):
                        raise
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_audit_log_agent"
                    " ON audit_log(agent, logged_at DESC)"
                )

        if from_version < 14:
            # v14 (#63): timestamps labctl wrote from Python were naive local
            # time (claims' acquired_at/last_activity/expires_at, activity
            # logged_at); everything is UTC now, as CURRENT_TIMESTAMP columns
            # already were. Converted in the host's zone (/etc/localtime); in the
            # repeated hour of a DST fall-back, the first (daylight)
            # occurrence is assumed.
            # Not idempotent (a second pass would shift again), so take the
            # write lock and re-check: another process may have just done it.
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            done = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()
            if (done[0] or 0) < 14:
                _local_to_utc(
                    conn, "claims", ("acquired_at", "last_activity", "expires_at")
                )
                _local_to_utc(conn, "audit_log", ("logged_at",), millis=True)

        if from_version < 15:
            # v15 (#73): claims.hold — 'session' claims are kept alive by
            # their MCP session (heartbeats) instead of lasting a fixed
            # duration. Existing claims are fixed.
            has_table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table'"
                " AND name = 'claims'"
            ).fetchone()
            if has_table:
                try:
                    conn.execute(
                        "ALTER TABLE claims ADD COLUMN hold TEXT NOT NULL"
                        " DEFAULT 'fixed'"
                    )
                except sqlite3.OperationalError as e:
                    if "duplicate column" not in str(e):
                        raise
                # Every MCP tool call looks up its caller's claims (active
                # or not) and whether a later claim is on the same board.
                # A hand-made table may lack a column: skip its index then.
                cols = {r[1] for r in conn.execute("PRAGMA table_info(claims)")}
                for name, needs, sql in (
                    (
                        "idx_claims_holder_session",
                        {"session_id"},
                        "ON claims(session_id)",
                    ),
                    (
                        "idx_claims_holder_owner",
                        {"owner"},
                        "ON claims(owner) WHERE owner IS NOT NULL",
                    ),
                    (
                        "idx_claims_sbc_latest",
                        {"sbc_id", "id"},
                        "ON claims(sbc_id, id)",
                    ),
                ):
                    if needs <= cols:
                        conn.execute(f"CREATE INDEX IF NOT EXISTS {name} {sql}")

        if from_version < 16:
            _migrate_v16_custody(conn)

        if from_version < 17:
            # v17 (#94 part 2): power samples, watches, poller heartbeat.
            for statement in POWER_SAMPLES_DDL:
                conn.execute(statement)

        if from_version < 18:
            _migrate_v18_custody(conn)

        if from_version < 19:
            # v19 (#141): when each plug outlet was last switched off and on.
            for statement in OUTLET_SWITCHES_DDL:
                conn.execute(statement)

        if from_version < 20:
            _migrate_v20_recovery_usb(conn)

        # OR IGNORE: tolerate a concurrent process that has already
        # bumped schema_version to the current value during a race.
        conn.execute(
            "INSERT OR IGNORE INTO schema_version (version) VALUES (?)",
            (SCHEMA_VERSION,),
        )

    @contextmanager
    def connect(self) -> Generator[sqlite3.Connection, None, None]:
        """
        Get a database connection as a context manager.

        The ``timeout=`` arg makes ``sqlite3`` poll the busy lock for
        up to ``self.timeout_seconds`` before raising
        ``OperationalError``; the per-connection ``busy_timeout`` pragma
        is a belt-and-suspenders for sqlite3 stdlib versions where the
        ``timeout=`` plumbing has historically been buggy.

        Inside :meth:`snapshot`, in the same thread or asyncio task, it
        yields the snapshot's connection instead. That connection is left
        open, and its transaction kept.

        Yields:
            SQLite connection with row factory set to sqlite3.Row.
        """
        pinned = self._snapshot.get()
        if pinned is not None:
            yield pinned
            return
        conn = sqlite3.connect(self.db_path, timeout=self.timeout_seconds)
        conn.row_factory = sqlite3.Row
        # Best-effort per-connection tuning. A caller without OS-level
        # write permission on the DB file opens the connection just
        # fine for reads, but SQLite refuses to execute write-side
        # pragmas on that connection ("attempt to write a readonly
        # database"). We log at debug and continue so unprivileged
        # readers (callers outside the ``labctl`` group, ad-hoc CLI
        # users, etc.) keep working after the WAL switch. Writable
        # connections still get the full tuning.
        for pragma in (
            # Mirrors the connect() timeout; belt-and-suspenders for
            # sqlite3 stdlib versions where `timeout=` plumbing has
            # historically been buggy.
            f"PRAGMA busy_timeout = {int(self.timeout_seconds * 1000)}",
            # synchronous=NORMAL is per-connection (not persisted in
            # the file like journal_mode), so it must be set on every
            # connect for writers. Pairs with WAL for substantially
            # faster commits at the cost of a few seconds of write
            # loss on a hard power failure — acceptable for a lab DB.
            "PRAGMA synchronous = NORMAL",
            # FK enforcement is per-connection. Irrelevant for a
            # read-only connection (no writes to enforce against).
            "PRAGMA foreign_keys = ON",
        ):
            try:
                conn.execute(pragma)
            except sqlite3.OperationalError as e:
                logger.debug(
                    "connect(%s): pragma %r failed (read-only connection?): %s",
                    self.db_path,
                    pragma,
                    e,
                )
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @contextmanager
    def snapshot(self) -> Generator[sqlite3.Connection, None, None]:
        """Read in one transaction, from one consistent view.

        Inside the block, every query made through this Database (execute,
        execute_one, connect, and so any manager method) uses one
        connection. Its ``BEGIN`` and first read fix the view, so all the
        queries see the database as it was at that moment. Under WAL,
        writers carry on meanwhile; the snapshot doesn't see their writes.

        The pin is per context (a ContextVar): per thread, and per asyncio
        task. A task started inside the block inherits it, as contexts
        are copied; one started before doesn't.

        The connection is ``query_only``: a write inside the block fails
        instead of being lost. A nested call joins the open snapshot.

        Yields:
            The snapshot's connection.
        """
        pinned = self._snapshot.get()
        if pinned is not None:
            yield pinned
            return
        with self.connect() as conn:
            conn.execute("PRAGMA query_only = ON")
            conn.execute("BEGIN")
            # A deferred transaction takes its read snapshot at its first
            # read, not at BEGIN.
            conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()
            token = self._snapshot.set(conn)
            try:
                yield conn
            finally:
                self._snapshot.reset(token)
                conn.rollback()

    @contextmanager
    def write_transaction(self) -> Generator[sqlite3.Connection, None, None]:
        """One write transaction (``BEGIN IMMEDIATE``: the write lock from
        the start), committed when the block ends and rolled back if it
        raises. As in :meth:`snapshot`, every query made through this
        Database inside the block, in the same thread or asyncio task,
        uses its connection, so what the block reads stays true until it
        writes. It can't be opened inside a snapshot or another one.

        Yields:
            The transaction's connection.
        """
        if self._snapshot.get() is not None:
            raise RuntimeError("write_transaction inside a snapshot or transaction")
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            token = self._snapshot.set(conn)
            try:
                yield conn
            finally:
                self._snapshot.reset(token)

    def execute(
        self,
        sql: str,
        params: tuple = (),
    ) -> list[sqlite3.Row]:
        """
        Execute SQL and return all results.

        Args:
            sql: SQL statement
            params: Query parameters

        Returns:
            List of result rows
        """
        with self.connect() as conn:
            cursor = conn.execute(sql, params)
            return cursor.fetchall()

    def execute_one(
        self,
        sql: str,
        params: tuple = (),
    ) -> Optional[sqlite3.Row]:
        """
        Execute SQL and return single result.

        Args:
            sql: SQL statement
            params: Query parameters

        Returns:
            Single result row or None
        """
        with self.connect() as conn:
            cursor = conn.execute(sql, params)
            return cursor.fetchone()

    def execute_insert(
        self,
        sql: str,
        params: tuple = (),
    ) -> int:
        """
        Execute INSERT and return last row ID.

        Args:
            sql: INSERT statement
            params: Query parameters

        Returns:
            ID of inserted row
        """
        with self.connect() as conn:
            cursor = conn.execute(sql, params)
            return cursor.lastrowid

    def execute_modify(
        self,
        sql: str,
        params: tuple = (),
    ) -> int:
        """
        Execute UPDATE/DELETE and return affected row count.

        Args:
            sql: UPDATE or DELETE statement
            params: Query parameters

        Returns:
            Number of affected rows
        """
        with self.connect() as conn:
            cursor = conn.execute(sql, params)
            return cursor.rowcount


class ReadOnlyDatabase(Database):
    """An existing database, only read: never created, written, migrated
    or switched to WAL, for a reader that may be root (``sudo labctl mcp
    ps``, #138). Its schema must be the one this labctl reads."""

    def initialize(self) -> None:
        with self._init_lock:
            if self._initialized:
                return
            with self.connect() as conn:
                row = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' "
                    "AND name = 'schema_version'"
                ).fetchone()
                version = (
                    conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[
                        0
                    ]
                    if row
                    else None
                )
            if version != SCHEMA_VERSION:
                raise DatabaseRefusedError(
                    f"database {self.db_path} is schema v{version}, and this "
                    f"labctl reads v{SCHEMA_VERSION} only"
                )
            self._initialized = True

    @contextmanager
    def connect(self) -> Generator[sqlite3.Connection, None, None]:
        pinned = self._snapshot.get()
        if pinned is not None:
            yield pinned
            return
        uri = self.db_path.absolute().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=self.timeout_seconds)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute(f"PRAGMA busy_timeout = {int(self.timeout_seconds * 1000)}")
            conn.execute("PRAGMA query_only = ON")
            yield conn
        finally:
            conn.close()


def get_database(
    db_path: Path, *, timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
) -> Database:
    """
    Get an initialized database instance.

    Args:
        db_path: Path to database file.
        timeout_seconds: SQLite busy-wait. Usually wired from
            ``Config.database.timeout_seconds``; default 10s.

    Returns:
        Initialized Database instance.
    """
    db = Database(db_path, timeout_seconds=timeout_seconds)
    db.initialize()
    return db


def _system_zone():
    """The host's own zone (``/etc/localtime``), which the labctl services
    ran in when they wrote local times, whatever ``TZ`` the process doing
    the migration has; None if it can't be read (then the process's local
    zone is used)."""
    try:
        from zoneinfo import ZoneInfo

        with open("/etc/localtime", "rb") as f:
            return ZoneInfo.from_file(f)
    except Exception:  # noqa: BLE001 - no tzdata / not Linux
        return None


def _local_to_utc(
    conn: sqlite3.Connection, table: str, columns: tuple, *, millis: bool = False
) -> None:
    """Rewrite naive local-time ``columns`` of ``table`` as UTC (schema v14).
    A missing table, or a value that isn't a timestamp, is left alone."""
    from datetime import datetime

    from labctl.core import timeutil

    zone = _system_zone()
    has_table = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
    ).fetchone()
    if not has_table:
        return
    present = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
    for column in columns:
        if column not in present:
            continue
        rows = conn.execute(
            f"SELECT id, {column} FROM {table} WHERE {column} LIKE '%.%'"
        ).fetchall()
        updates = []
        for row_id, value in rows:
            # Python wrote these with a fraction; a value without one came
            # from DEFAULT CURRENT_TIMESTAMP, which is UTC already.
            try:
                local = datetime.fromisoformat(str(value).replace("T", " "))
            except ValueError:
                continue
            if local.tzinfo is not None:
                continue  # already carries its offset
            # fold=0: the first (daylight) occurrence of a repeated hour.
            aware = local.replace(tzinfo=zone) if zone else local.astimezone()
            stored = timeutil.to_db_ms(aware) if millis else timeutil.to_db(aware)
            updates.append((stored, row_id))
        conn.executemany(f"UPDATE {table} SET {column} = ? WHERE id = ?", updates)


# v16 columns of claims (#84), in the order the fresh schema has them.
_V16_CLAIM_COLUMNS = (
    ("custody_id", "TEXT"),
    ("release_summary", "TEXT"),
    ("release_functional_state", "TEXT"),
    (
        "release_functional",
        "TEXT CHECK(release_functional IN ('yes','no','unknown')"
        " OR release_functional IS NULL)",
    ),
    ("release_fingerprint", "TEXT"),
    ("release_observed", "TEXT"),
)


def _migrate_v16_custody(conn: sqlite3.Connection) -> None:
    """v16 (#84): custody identity and release statements on claims.

    Adds the columns (tolerating ones already there: another process may
    have just migrated, or a pre-release build added some) and backfills
    so existing history keeps its continuity under the default rule:
    ``custody_id`` as :func:`labctl.core.models.derived_custody_id` gives
    it (``web`` claims were made by the REST API, whose actor is
    ``api:<user>``), and ``release_functional = 'unknown'`` on claims their holder
    released (a release by a client that passed no statement says
    "unknown"). Only NULLs are filled, so running it twice changes nothing.
    It also adds idx_audit_log_entity_time, which the observed state at
    release reads a board's latest event through, and
    idx_audit_log_entity_name_time, which device custody reads the rows
    it finds by board name through (configuration changes, bindings).
    A database without a claims table has nothing to migrate; a hand-made
    table lacking a column the backfill or the index reads skips that step.
    """
    from labctl.core.models import derived_custody_id

    has_table = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'claims'"
    ).fetchone()
    if not has_table:
        return
    for name, decl in _V16_CLAIM_COLUMNS:
        try:
            conn.execute(f"ALTER TABLE claims ADD COLUMN {name} {decl}")
        except sqlite3.OperationalError as e:
            if "duplicate column" not in str(e):
                raise
    cols = {r[1] for r in conn.execute("PRAGMA table_info(claims)")}
    if {"id", "session_id", "session_kind"} <= cols:
        owner = "owner" if "owner" in cols else "NULL"
        rows = conn.execute(
            f"SELECT id, session_id, session_kind, {owner} FROM claims"
            " WHERE custody_id IS NULL"
        ).fetchall()
        for claim_id, session_id, session_kind, claim_owner in rows:
            conn.execute(
                "UPDATE claims SET custody_id = ? WHERE id = ?",
                (
                    derived_custody_id(
                        session_id or "", session_kind or "", claim_owner
                    ),
                    claim_id,
                ),
            )
    if "release_reason" in cols:
        conn.execute(
            "UPDATE claims SET release_functional = 'unknown'"
            " WHERE release_reason = 'released' AND release_functional IS NULL"
        )
    if "sbc_id" in cols:
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_claims_custody"
            " ON claims(sbc_id, custody_id)"
        )
    # A board's latest event of a kind (observed state at release) reads
    # newest first within (entity_type, entity_id).
    audit_cols = {r[1] for r in conn.execute("PRAGMA table_info(audit_log)")}
    if {"entity_type", "entity_id", "logged_at"} <= audit_cols:
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_audit_log_entity_time"
            " ON audit_log(entity_type, entity_id, logged_at)"
        )
    if {"entity_type", "entity_name", "logged_at"} <= audit_cols:
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_audit_log_entity_name_time"
            " ON audit_log(entity_type, entity_name, logged_at)"
        )


def _migrate_v18_custody(conn: sqlite3.Connection) -> None:
    """v18 (#86): declared changes (custody_changes) and the per-board
    acknowledgement setting (sbcs.custody_ack_required, 0 on every existing
    board, so nothing an existing board does changes).

    Tolerates a column or table already there (another process may have
    just migrated). A database without an sbcs table gets no column; one
    without a claims table gets the custody_changes table anyway (its
    foreign key is only checked on writes).
    """
    has_sbcs = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'sbcs'"
    ).fetchone()
    if has_sbcs:
        name, decl = CUSTODY_ACK_COLUMN
        try:
            conn.execute(f"ALTER TABLE sbcs ADD COLUMN {name} {decl}")
        except sqlite3.OperationalError as e:
            if "duplicate column" not in str(e):
                raise
    for statement in CUSTODY_CHANGES_DDL:
        conn.execute(statement)


def _migrate_v20_recovery_usb(conn: sqlite3.Connection) -> None:
    """v20 (#72): sbcs.recovery_usb_path and recovery_usb_vid_pid. Tolerates
    columns already there (another process may have just migrated), and a
    database without an sbcs table."""
    has_sbcs = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'sbcs'"
    ).fetchone()
    if not has_sbcs:
        return
    for column in RECOVERY_USB_COLUMNS:
        try:
            conn.execute(f"ALTER TABLE sbcs ADD COLUMN {column}")
        except sqlite3.OperationalError as e:
            if "duplicate column" not in str(e):
                raise
    conn.execute(RECOVERY_USB_INDEX)


def _executescript_atomic(conn: sqlite3.Connection, sql: str) -> None:
    """Run DDL in one explicit transaction to avoid slow statement commits."""
    conn.executescript(f"BEGIN;\n{sql}\nCOMMIT;")
