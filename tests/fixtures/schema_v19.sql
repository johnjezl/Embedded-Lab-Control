-- The schema a fresh labctl database had at schema version 19: the code
-- of commit 89f189b (the last before #72), dumped once with
--   Database(path).initialize(); sqlite3 .iterdump()
-- from that commit's src/labctl/core/database.py. Vendored so the v19 ->
-- v20 upgrade test runs from a shallow checkout (CI: fetch-depth 1).
-- Generated; don't edit by hand.
CREATE TABLE actuator_channels (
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
CREATE TABLE actuators (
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
CREATE TABLE audit_log (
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
CREATE TABLE bindings (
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
CREATE TABLE claim_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    claim_id INTEGER NOT NULL,
    requested_by TEXT NOT NULL,
    reason TEXT NOT NULL,
    requested_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    acknowledged INTEGER NOT NULL DEFAULT 0,  -- SQLite boolean
    FOREIGN KEY (claim_id) REFERENCES claims(id) ON DELETE CASCADE
);
CREATE TABLE claims (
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
CREATE TABLE custody_changes (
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
);
CREATE TABLE images (
    name TEXT PRIMARY KEY,
    uploaded_by TEXT,
    size INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    file_id TEXT,
    uploaded_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE network_addresses (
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
CREATE TABLE outlet_switches (
    plug_type TEXT NOT NULL,
    address TEXT NOT NULL,  -- outlet_key form: trimmed, case-folded
    plug_index INTEGER NOT NULL,
    off_at TIMESTAMP,  -- UTC: the last power-off sent (switched or may have)
    off_for REAL,  -- seconds that off asked the outlet to stay off (a cycle's
                   -- delay); NULL for a plain power-off
    on_at TIMESTAMP,  -- UTC: the last power-on confirmed
    PRIMARY KEY (plug_type, address, plug_index)
);
CREATE TABLE power_plugs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sbc_id INTEGER UNIQUE NOT NULL,
    plug_type TEXT NOT NULL,  -- tasmota, kasa, shelly
    address TEXT NOT NULL,  -- IP or hostname
    plug_index INTEGER DEFAULT 1,  -- For multi-outlet strips
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (sbc_id) REFERENCES sbcs(id) ON DELETE CASCADE
);
CREATE TABLE power_poller (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    instance TEXT NOT NULL,  -- the poller's random id (pids repeat across hosts)
    pid INTEGER,
    hostname TEXT,
    started_at TIMESTAMP NOT NULL,
    heartbeat_at TIMESTAMP NOT NULL,
    status_json TEXT  -- per-strip state, for diagnostics
);
CREATE TABLE power_samples (
    id INTEGER PRIMARY KEY,
    sbc_id INTEGER NOT NULL,
    measured_at TIMESTAMP NOT NULL,  -- UTC, when the read completed
    watts REAL NOT NULL,
    volts REAL,
    amps REAL,
    outlet_on INTEGER,  -- 1, 0, or NULL when the device didn't say
    FOREIGN KEY (sbc_id) REFERENCES sbcs(id) ON DELETE CASCADE
);
CREATE TABLE power_watches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sbc_id INTEGER NOT NULL,
    requested_by TEXT,  -- the actor that asked (activity attribution)
    started_at TIMESTAMP NOT NULL,
    expires_at TIMESTAMP NOT NULL,  -- set to the stop time when stopped
    FOREIGN KEY (sbc_id) REFERENCES sbcs(id) ON DELETE CASCADE
);
CREATE TABLE sbcs (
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
        CHECK(custody_ack_required IN (0, 1))
);
CREATE TABLE schema_version (
    version INTEGER PRIMARY KEY,
    applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
INSERT INTO "schema_version" VALUES(19,'2026-12-26 09:07:43');
CREATE TABLE sdwire_assignments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sbc_id INTEGER UNIQUE NOT NULL,
    sdwire_device_id INTEGER NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (sbc_id) REFERENCES sbcs(id) ON DELETE CASCADE,
    FOREIGN KEY (sdwire_device_id) REFERENCES sdwire_devices(id) ON DELETE CASCADE
);
CREATE TABLE sdwire_devices (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT UNIQUE NOT NULL,
    serial_number TEXT UNIQUE NOT NULL,
    device_type TEXT NOT NULL DEFAULT 'sdwirec',  -- sdwire, sdwirec, sdwire3
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE serial_devices (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT UNIQUE NOT NULL,
    usb_path TEXT UNIQUE NOT NULL,
    vendor TEXT,
    model TEXT,
    serial_number TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE serial_ports (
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
CREATE TABLE status_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sbc_id INTEGER NOT NULL,
    status TEXT NOT NULL,
    details TEXT,
    logged_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (sbc_id) REFERENCES sbcs(id) ON DELETE CASCADE
);
CREATE INDEX idx_sbcs_project ON sbcs(project);
CREATE INDEX idx_sbcs_status ON sbcs(status);
CREATE INDEX idx_serial_devices_usb_path ON serial_devices(usb_path);
CREATE INDEX idx_serial_ports_sbc ON serial_ports(sbc_id);
CREATE INDEX idx_serial_ports_device ON serial_ports(device_path);
CREATE UNIQUE INDEX idx_serial_ports_alias ON serial_ports(alias) WHERE alias IS NOT NULL;
CREATE INDEX idx_sdwire_assignments_sbc ON sdwire_assignments(sbc_id);
CREATE INDEX idx_status_log_sbc ON status_log(sbc_id);
CREATE INDEX idx_status_log_logged_at ON status_log(logged_at);
CREATE INDEX idx_audit_log_entity ON audit_log(entity_type, entity_id);
CREATE INDEX idx_audit_log_entity_time
    ON audit_log(entity_type, entity_id, logged_at);
CREATE INDEX idx_audit_log_entity_name_time
    ON audit_log(entity_type, entity_name, logged_at);
CREATE INDEX idx_audit_log_logged_at ON audit_log(logged_at DESC);
CREATE INDEX idx_audit_log_actor ON audit_log(actor, logged_at DESC);
CREATE INDEX idx_audit_log_source ON audit_log(source, logged_at DESC);
CREATE INDEX idx_audit_log_agent ON audit_log(agent, logged_at DESC);
CREATE UNIQUE INDEX idx_claims_active_sbc
    ON claims(sbc_id) WHERE released_at IS NULL;
CREATE INDEX idx_claims_session
    ON claims(session_id) WHERE released_at IS NULL;
CREATE INDEX idx_claims_agent
    ON claims(agent_name) WHERE released_at IS NULL;
CREATE INDEX idx_claims_expiry
    ON claims(expires_at) WHERE released_at IS NULL;
CREATE INDEX idx_claims_holder_session ON claims(session_id);
CREATE INDEX idx_claims_holder_owner
    ON claims(owner) WHERE owner IS NOT NULL;
CREATE INDEX idx_claims_sbc_latest ON claims(sbc_id, id);
CREATE INDEX idx_claims_custody ON claims(sbc_id, custody_id);
CREATE INDEX idx_claim_requests_claim
    ON claim_requests(claim_id);
CREATE INDEX idx_actuator_channels_actuator
    ON actuator_channels(actuator_id);
CREATE INDEX idx_bindings_sbc ON bindings(sbc_id);
CREATE INDEX idx_bindings_actuator_channel
    ON bindings(actuator_channel_id);
CREATE INDEX idx_power_samples_sbc_time ON power_samples(sbc_id, measured_at);
CREATE INDEX idx_power_samples_time ON power_samples(measured_at);
CREATE INDEX idx_power_watches_expiry ON power_watches(expires_at);
CREATE INDEX idx_custody_changes_claim ON custody_changes(claim_id, id);
DELETE FROM "sqlite_sequence";
