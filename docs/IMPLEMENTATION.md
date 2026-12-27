# Lab Controller System - Implementation Plan

## Overview

This document outlines the phased implementation of the Lab Controller System. Each milestone is designed to deliver incremental, usable functionality while building toward the complete system.

## Icon Key

| Icon | Meaning |
|------|---------|
| ☐ | Not started |
| ✅ | Complete |
| ⏸️ | Deferred to later phase |
| 🔗 | Has dependency on another milestone (shown as ⏸️🔗 or ☐🔗) |

## Milestone Summary

| Milestone | Focus | Deliverable |
|-----------|-------|-------------|
| M1 | Foundation | udev rules, ser2net, basic CLI |
| M2 | Data Layer | Database, resource management |
| M3 | Power Control | Smart plug integration |
| M4 | CLI Completion | Full CLI functionality |
| M5 | Web Interface | Dashboard and REST API |
| M6 | Multi-Client Serial | Shared serial access |
| M7 | Monitoring | Health checks and status tracking |
| Auth | Authentication | Web login, API keys, CSRF |
| Claims | Hardware claims | Exclusive access coordination (PR #1; enforcement PRs #22/#24/#25) |
| Actuators | USB relays + bindings | Relay channels bound to (SBC, purpose); `pre_power` straps (PR #4, #37) |
| Release | PyPI release | P0 installable, P1 safety, P2 publish (done; 0.2.0 on PyPI 2026-10-31; sudoers follow-up #47) |

---

## Milestone 1: Foundation

**Goal**: Establish deterministic serial access with basic CLI for listing and connecting.

### Prerequisites
- ✅ Ubuntu development machine with USB ports
- ✅ At least one powered USB hub
- ✅ At least one USB-TTL adapter
- ✅ ser2net installed (`apt install ser2net`)

### TODO List

#### 1.1 Project Setup
- ✅ Create project directory structure
  ```
  mkdir -p labctl/{src/labctl,config/udev,docs,tests,scripts}
  ```
- ✅ Initialize Python project
  - ✅ Create `pyproject.toml` with dependencies (click, pyyaml)
  - ✅ Create virtual environment
  - ✅ Create `src/labctl/__init__.py`

#### 1.2 udev Rules System
- ✅ Create discovery script `scripts/discover-usb-serial.sh`
  - ✅ Enumerate all connected ttyUSB/ttyACM devices
  - ✅ Extract KERNELS path for each
  - ✅ Output in format suitable for rule generation (table and JSON)
- ✅ Create udev rule template generator `scripts/generate-udev-rules.py`
  - ✅ Input: mapping of physical port to logical name (YAML)
  - ✅ Output: `/etc/udev/rules.d/99-lab-serial.rules`
- ✅ Document physical hub layout
  - ✅ Create `docs/HARDWARE_MAP.md`
  - ✅ Diagram of hub topology
  - ✅ Port assignment table
- ✅ Create installation script `scripts/install-udev.sh`
  - ✅ Copy rules to `/etc/udev/rules.d/`
  - ✅ Reload udev rules
  - ✅ Trigger udev to create symlinks
- ✅ Verify symlinks created under `/dev/lab/`

#### 1.3 ser2net Configuration
- ✅ Create ser2net config generator `src/labctl/serial/ser2net.py`
  - ✅ Function to generate YAML config from port mapping
  - ✅ Support for baud rate configuration
  - ✅ Default options (local, no kickolduser)
- ✅ Create initial config `/etc/ser2net.yaml`
  - ✅ Configure 5 ports (TCP 4000-4004)
- ✅ Enable and start ser2net service
  ```
  sudo systemctl enable ser2net
  sudo systemctl start ser2net
  ```
- ✅ Verify TCP access works
  - ✅ Test with `nc localhost <port>`
  - ✅ Test with `labctl console` (replaces picocom/minicom)

#### 1.4 Basic CLI Structure
- ✅ Create CLI entry point `src/labctl/cli.py`
  - ✅ Use Click framework
  - ✅ Implement command groups
- ✅ Implement `labctl ports` command
  - ✅ List `/dev/lab/*` symlinks
  - ✅ Show device path, symlink name
  - ✅ Show if ser2net port is configured
- ✅ Implement `labctl connect <port-name>` command
  - ✅ Open TCP connection to ser2net port
  - ✅ Spawn `nc` or `telnet` for TCP, `picocom` for direct
- ✅ Create console entry point in `pyproject.toml`
  ```toml
  [project.scripts]
  labctl = "labctl.cli:main"
  ```
- ✅ Test CLI installation with `pip install -e .`

#### 1.5 Configuration File
- ✅ Create config loader `src/labctl/core/config.py`
  - ✅ Load YAML config from `~/.config/labctl/config.yaml`
  - ✅ Support environment variable overrides (LABCTL_DEV_DIR, etc.)
  - ✅ Provide sensible defaults
- ✅ Create default config template `config/labctl.yaml.example`
- ✅ Add config initialization to CLI (`-c/--config` option)

### Acceptance Criteria
- ✅ USB-TTL adapters appear as `/dev/lab/<name>` symlinks
- ✅ Unplugging and replugging maintains same symlink name
- ✅ `labctl ports` lists all configured serial ports
- ✅ `labctl connect <port>` opens serial console via TCP
- ✅ ser2net survives service restart

---

## Milestone 2: Data Layer

**Goal**: Implement persistent storage for SBC resources and CLI management commands.

### TODO List

#### 2.1 Database Setup
- ✅ Create database module `src/labctl/core/database.py`
  - ✅ SQLite connection management
  - ✅ Schema initialization
  - ✅ Migration support (simple version table)
- ✅ Implement schema from ARCHITECTURE.md
  - ✅ `sbcs` table
  - ✅ `serial_ports` table
  - ✅ `network_addresses` table
  - ✅ `power_plugs` table
  - ✅ `status_log` table
  - ✅ `audit_log` table
- ✅ Create database initialization on first run
- ✅ Add database path to config

#### 2.2 Data Models
- ✅ Create models module `src/labctl/core/models.py`
  - ✅ `SBC` dataclass
  - ✅ `SerialPort` dataclass
  - ✅ `NetworkAddress` dataclass
  - ✅ `PowerPlug` dataclass
  - ✅ `Status` enum
- ✅ Implement model serialization (to/from database)

#### 2.3 Resource Manager
- ✅ Create manager module `src/labctl/core/manager.py`
  - ✅ `ResourceManager` class
  - ✅ CRUD operations for SBCs
  - ✅ Port assignment operations
  - ✅ Network address operations
  - ✅ Query/filter operations

#### 2.4 CLI SBC Management Commands
- ✅ Implement `labctl list`
  - ✅ Tabular output of all SBCs
  - ✅ Columns: name, project, status, console port, IP
  - ✅ Filter by `--project` and `--status`
- ✅ Implement `labctl add <name>`
  - ✅ Options: `--project`, `--description`
  - ✅ Validate unique name
- ✅ Implement `labctl remove <name>`
  - ✅ Confirm before deletion
  - ✅ Cascade delete related records
- ✅ Implement `labctl info <name>`
  - ✅ Detailed view of single SBC
  - ✅ All ports, addresses, power plug
- ✅ Implement `labctl edit <name>`
  - ✅ Update project, description

#### 2.5 CLI Port Assignment Commands
- ✅ Implement `labctl port assign <sbc> <type> <device>`
  - ✅ Types: console, jtag, debug
  - ✅ Auto-assign TCP port from pool
  - ✅ `--tcp-port` override
  - ✅ `--baud` option
- ✅ Implement `labctl port remove <sbc> <type>`
- ✅ Implement `labctl port list`
  - ✅ Show all port assignments
  - ✅ Show unassigned `/dev/lab/*` devices (`--unassigned` flag)

#### 2.6 CLI Network Commands
- ✅ Implement `labctl network set <sbc> <type> <ip>`
  - ✅ Types: ethernet, wifi
  - ✅ Options: `--mac`, `--hostname`
- ✅ Implement `labctl network remove <sbc> <type>`

#### 2.7 ser2net Integration
- ✅ Update ser2net config generator
  - ✅ Read assignments from database
  - ✅ Generate complete config
- ✅ Implement `labctl ser2net generate`
  - ✅ Output to stdout or file
  - ✅ `--install` flag to write `ser2net.config_file` (default `/etc/ser2net.yaml`)
- ✅ Implement `labctl ser2net reload`
  - ✅ Restart ser2net service

### Acceptance Criteria
- ✅ SBC records persist across restarts
- ✅ `labctl add/remove/list/info` work correctly
- ✅ Port assignments update ser2net config
- ✅ `labctl console <sbc>` works with named SBCs (implemented in M4)

---

## Milestone 3: Power Control

**Goal**: Integrate smart plug control for remote power management.

### TODO List

#### 3.1 Power Controller Framework
- ✅ Create power module `src/labctl/power/`
- ✅ Define abstract base `src/labctl/power/base.py`
  - ✅ `PowerController` ABC
  - ✅ Methods: `power_on`, `power_off`, `power_cycle`, `get_state`
  - ✅ `PowerState` enum: ON, OFF, UNKNOWN
- ✅ Create controller factory
  - ✅ Return correct implementation based on plug type

#### 3.2 Tasmota Implementation
- ✅ Create `src/labctl/power/tasmota.py`
  - ✅ HTTP API client
  - ✅ Implement all `PowerController` methods
  - ✅ Handle multi-relay devices (index parameter)
  - ✅ Error handling and timeouts
- ⏸️ Test with actual Tasmota device (pending hardware)

#### 3.3 Kasa Implementation (Optional)
- ✅ Add `python-kasa` dependency (optional)
- ✅ Create `src/labctl/power/kasa.py`
  - ✅ Async wrapper for python-kasa
  - ✅ Implement all `PowerController` methods
- ✅ Test with Kasa device if available

#### 3.4 Shelly Implementation (Optional)
- ✅ Create `src/labctl/power/shelly.py`
  - ✅ HTTP API client
  - ✅ Implement all `PowerController` methods
- ⏸️ Test with Shelly device if available

#### 3.5 CLI Plug Assignment
- ✅ Implement `labctl plug assign <sbc> <type> <address>`
  - ✅ Types: tasmota, kasa, shelly
  - ✅ `--index` for multi-outlet strips
- ✅ Implement `labctl plug remove <sbc>`

#### 3.6 CLI Power Commands
- ✅ Implement `labctl power <sbc> on`
- ✅ Implement `labctl power <sbc> off`
- ✅ Implement `labctl power <sbc> cycle`
  - ✅ `--delay` option (default 2s)
- ✅ Implement `labctl power <sbc> status`
- ✅ Implement `labctl power-all on|off`
  - ✅ `--project` filter
  - ✅ Confirmation prompt

### Acceptance Criteria
- ✅ Can assign smart plugs to SBCs in database
- ✅ `labctl power <sbc> on/off/cycle` controls actual hardware
- ✅ `labctl power <sbc> status` shows current power state
- ✅ Power operations logged in audit log

---

## Milestone 4: CLI Completion

**Goal**: Polish CLI with all planned commands and improved UX.

### TODO List

#### 4.1 Console Commands Enhancement
- ✅ Improve `labctl console <sbc>`
  - ✅ Auto-detect port type (prefer console)
  - ✅ `--type` option for jtag/debug
  - ✅ Better error messages
- ✅ Implement `labctl log <sbc>`
  - ✅ Connect and log to file
  - ✅ `--follow` for continuous output
  - ✅ `--lines` to capture N lines then exit
  - ✅ Timestamped output

#### 4.2 Status Commands
- ✅ Implement `labctl status`
  - ✅ Overview of all SBCs
  - ✅ Color-coded status (green/red/yellow)
  - ✅ `--watch` for continuous update
- ✅ Implement `labctl health-check` (implemented in M7)
  - ✅ Ping all SBCs
  - ✅ Check serial port availability
  - ✅ Check power plug connectivity
  - ✅ Summary report

#### 4.3 SSH Integration
- ✅ Implement `labctl ssh <sbc>`
  - ✅ Look up IP from database
  - ✅ Spawn SSH with configured user
  - ✅ `--user` override
- ✅ Store default SSH user in SBC record

#### 4.4 Import/Export
- ✅ Implement `labctl export`
  - ✅ Export all SBCs to YAML/JSON
  - ✅ `--format` option
- ✅ Implement `labctl import <file>`
  - ✅ Import SBC definitions
  - ✅ Handle conflicts (skip/update/error)

#### 4.5 CLI Polish
- ✅ Add `--verbose` global flag (already exists)
- ✅ Add `--quiet` global flag
- ✅ Improve help text for all commands
- ✅ Add command aliases (ls=list, rm=remove, show=info, on/off=power)
- ✅ Add shell completion support
  - ✅ Bash completion
  - ✅ Zsh completion
  - ✅ Fish completion

#### 4.6 Error Handling
- ✅ Consistent error message format
- ✅ Meaningful exit codes
- ✅ Graceful handling of:
  - ✅ Missing database
  - ✅ Network timeouts
  - ✅ Invalid configurations

### Acceptance Criteria
- ✅ All CLI commands from spec implemented
- ✅ Consistent UX across all commands
- ✅ Helpful error messages
- ✅ Shell completion works

---

## Milestone 5: Web Interface

**Goal**: Provide web-based dashboard and REST API.

### TODO List

#### 5.1 Flask Application Setup
- ✅ Create web module `src/labctl/web/`
- ✅ Create Flask app `src/labctl/web/app.py`
  - ✅ Application factory pattern
  - ✅ Configuration loading
  - ✅ Database connection
- ✅ Add Flask dependencies (flask, flask-socketio)
- ✅ Create CLI command `labctl web`
  - ✅ Start web server
  - ✅ `--host` and `--port` options

#### 5.2 REST API - SBC Endpoints
- ✅ `GET /api/sbcs` - List all SBCs
- ✅ `GET /api/sbcs/<name>` - Get SBC details
- ✅ `POST /api/sbcs` - Create SBC
- ✅ `PUT /api/sbcs/<name>` - Update SBC
- ✅ `DELETE /api/sbcs/<name>` - Delete SBC
- ✅ Implement JSON serialization for models
- ✅ Error handling with proper HTTP status codes

#### 5.3 REST API - Power Endpoints
- ✅ `POST /api/sbcs/<name>/power` - Power control
  - ✅ Body: `{"action": "on|off|cycle"}`
- ✅ `GET /api/sbcs/<name>/power` - Power status

#### 5.4 REST API - Serial Endpoints
- ✅ `GET /api/sbcs/<name>/console/info` - Console connection info
- ✅ `GET /api/ports` - List available serial ports

#### 5.5 REST API - Status Endpoints
- ✅ `GET /api/health` - System health
- ✅ `GET /api/status` - All SBC statuses

#### 5.6 Web Dashboard - Templates
- ✅ Create base template with navigation
- ✅ Create dashboard page `templates/dashboard.html`
  - ✅ Grid of SBC cards
  - ✅ Status indicators
  - ✅ Quick action buttons
- ✅ Create SBC detail page `templates/sbc_detail.html`
  - ✅ All SBC information
  - ✅ Edit form
  - ✅ Port/network/plug assignment forms
- ✅ Create settings page `templates/settings.html`

#### 5.7 Web Dashboard - Styling
- ✅ Create CSS `static/css/style.css`
  - ✅ Clean, minimal design
  - ✅ Status colors (green/red/yellow)
  - ✅ Responsive layout
- ✅ Add JavaScript `static/js/app.js`
  - ✅ AJAX helpers
  - ⏸️ Status refresh (deferred)

#### 5.8 WebSocket - Real-time Updates
- ⏸️ Implement Flask-SocketIO integration (deferred to M6)
- ⏸️ Push status updates to connected clients
- ⏸️ Update dashboard without refresh

#### 5.9 Web Console (xterm.js)
- ✅ Add xterm.js to static assets (implemented in M6)
- ✅ Create console page `templates/console.html`
- ✅ Implement WebSocket bridge to ser2net
- ✅ Bidirectional data flow
- ⏸️ Multiple console tabs

### Acceptance Criteria
- ✅ REST API fully functional
- ✅ Dashboard shows all SBCs with status
- ✅ Can control power from web interface
- ✅ Web-based serial console works (implemented in M6)
- ⏸️ Real-time WebSocket status updates (would need Flask-SocketIO)

---

## Milestone 6: Multi-Client Serial Access

**Goal**: Enable multiple clients to simultaneously access serial streams.

### TODO List

#### 6.1 Requirements Analysis
- ✅ Document use cases
  - ✅ Multiple viewers (watch-only)
  - ✅ Single writer, multiple readers
  - ⏸️ Multiple writers (needs arbitration) - deferred, using first-writer-wins
- ✅ Decide on initial scope (likely: one writer, many readers)

#### 6.2 Serial Proxy Daemon
- ✅ Create proxy module `src/labctl/serial/proxy.py`
- ✅ Implement fan-out architecture
  - ✅ Single connection to ser2net (or direct serial)
  - ✅ Multiple client connections
  - ✅ Broadcast reads to all clients
- ✅ Write arbitration
  - ✅ Option A: First client gets write lock (implemented)
  - ⏸️ Option B: All clients can write (risk conflicts) - configurable
  - ⏸️ Option C: Queue-based writes - deferred
- ✅ Session management
  - ✅ Track connected clients
  - ✅ Graceful disconnect handling

#### 6.3 Proxy Configuration
- ✅ Add proxy settings to config
  - ✅ Proxy port range
  - ✅ Write policy
- ✅ Proxy port allocation scheme

#### 6.4 CLI Integration
- ⏸️ Update `labctl connect` to use proxy when multiple clients - deferred
- ✅ Add `labctl proxy start <sbc>` - start proxy for SBC, reconnecting across upstream serial drops by default; proxy is read-only unless `--allow-write` is set, with `--exit-on-disconnect` available for one-shot sessions
- ✅ Direct `labctl connect` / `labctl console` refuse while a shared proxy is active for that SBC
- ✅ Add `labctl proxy list` - list running proxies
- ✅ Add `labctl sessions <sbc>` - list connected clients

#### 6.5 Web Integration
- ✅ Create web console page with xterm.js
- ✅ WebSocket bridge for browser-to-proxy communication
- ⏸️ Show connected clients in UI - deferred

#### 6.6 Session Logging (Optional)
- ✅ Log all serial traffic to files
- ✅ Configurable log directory
- ✅ Log rotation with compression and cleanup

### Acceptance Criteria
- ✅ Multiple CLI clients can view same console
- ✅ Web and CLI can view same console simultaneously
- ✅ Write conflicts handled gracefully (first-writer-wins)
- ✅ No data loss on client disconnect

---

## Milestone 7: Monitoring and Health

**Goal**: Automated health checking and status tracking.

### TODO List

#### 7.1 Health Check Module
- ✅ Create health module `src/labctl/health/`
- ✅ Implement ping check
  - ✅ ICMP ping to SBC IPs
  - ✅ Configurable timeout
- ✅ Implement serial probe
  - ✅ Check if port opens successfully
  - ✅ Optional: Send probe string, check response
- ✅ Implement power check
  - ✅ Query plug status

#### 7.2 Health Check CLI
- ✅ Enhance `labctl health-check`
  - ✅ Run all check types
  - ✅ `--type ping|serial|power`
  - ✅ `--sbc <name>` for single SBC
  - ✅ Output: table with check results

#### 7.3 Status Tracking
- ✅ Update status on each check
- ✅ Store history in `status_log` table
- ✅ Retention policy (configurable days)

#### 7.4 Monitoring Daemon (Optional)
- ✅ Create daemon `src/labctl/health/daemon.py`
- ✅ Periodic health checks
- ✅ Configurable interval
- ✅ CLI command `labctl monitor`
  - ✅ `--foreground` for debug
  - ⏸️ `--daemon` for background (use systemd instead)
- ✅ Systemd service file

#### 7.5 Alerting (Future)
- ✅ Define alert conditions
  - ✅ SBC offline
  - ✅ Power state change
  - ✅ Serial disconnect
- ✅ Alert channels (stub for future)
  - ✅ Log file
  - ✅ Email (stub)
  - ✅ Slack webhook (stub)

#### 7.6 Status Dashboard Enhancements
- ✅ Historical status view
- ✅ Uptime tracking
- ✅ Status timeline

### Acceptance Criteria
- ✅ `labctl health-check` runs all checks
- ✅ Status history stored in database
- ✅ Dashboard shows current status
- ✅ Monitoring daemon runs in foreground

---

## Authentication

**Goal**: Protect web UI and API endpoints with optional authentication.

### TODO List

#### Auth Configuration
- ✅ Add `UserConfig` dataclass (username, password_hash, api_key)
- ✅ Add `AuthConfig` dataclass (enabled, users, secret_key, session_lifetime_minutes)
- ✅ Wire auth config into `Config.from_dict()` and `to_dict()`
- ✅ Auth disabled by default — existing deployments unaffected

#### Web Authentication
- ✅ Create auth module `src/labctl/web/auth.py`
  - ✅ User lookup by username and API key (constant-time comparison)
  - ✅ Password verification with `werkzeug.security`
  - ✅ Session-based CSRF token generation and validation
  - ✅ Login/logout routes via `auth_bp` Blueprint
- ✅ Create login page template `templates/login.html`
- ✅ Add logout button to navbar in `base.html`
- ✅ Add CSRF tokens to all POST forms (dashboard and sbc_detail)
- ✅ Wire auth into app factory (`app.py`)
  - ✅ `before_request` hook for session/API key enforcement
  - ✅ `before_request` hook for CSRF validation
  - ✅ Whitelist: login, logout, static files, `/api/health`
  - ✅ `csrf_token()` Jinja2 template global

#### API Authentication
- ✅ `X-API-Key` header authentication for all `/api/*` endpoints
- ✅ Constant-time key comparison with `hmac.compare_digest`
- ✅ `/api/health` remains open for monitoring tools

#### CLI User Management
- ✅ `labctl user hash-password` — generate password hash
- ✅ `labctl user generate-key` — generate random API key
- ✅ `labctl user add <username>` — interactive creation with YAML output
- ✅ `labctl user verify <username>` — verify password against config

#### Packaging Fix
- ✅ Add `[tool.setuptools.package-data]` to `pyproject.toml` for templates/static

#### Testing
- ✅ 14 auth integration tests covering login/logout, web redirect, API key, CSRF, health open, auth-disabled default
- ✅ All 188 tests passing (existing 174 + 14 new)

### Acceptance Criteria
- ✅ Auth disabled by default — all existing tests pass unchanged
- ✅ When enabled, web routes redirect to login
- ✅ When enabled, API routes require `X-API-Key` header
- ✅ `/api/health` always open
- ✅ CSRF tokens protect all state-changing web forms
- ✅ No new pip dependencies

---

## Appendix A: Dependencies

### Python Packages
```
click>=8.0
pyyaml>=6.0
requests>=2.28
# extras (pyproject.toml)
web:        flask>=3.0, flask-socketio>=5.0
mcp:        mcp>=2.2,<3
kasa:       python-kasa>=0.12 (Python 3.11+; 0.7.7 and tzdata on 3.10)
sdwire:     sdwire>=0.3 (Python 3.12+ only)
actuators:  pyserial>=3.5
dev:        pytest, pytest-cov, black==26.5.1, isort==9.0.1, flake8==7.4.1
```

### System Packages
```
ser2net
python3-venv
```

### Optional
```
picocom or minicom (for direct serial access)
```

## Appendix B: Testing Strategy

### Unit Tests (188 at M7; 2038 tests collected in total on 2026-10-29)
- ✅ Database operations (test_database.py - 8 tests)
- ✅ Model serialization (test_manager.py - 19 tests)
- ✅ Config loading (test_config.py - 17 tests)
- ✅ Power controller mocked (test_power.py - 19 tests)
- ✅ Serial proxy (test_proxy.py - 26 tests)
- ✅ Health checks (test_health.py - 28 tests)
- ✅ ser2net config (test_ser2net.py - 10 tests)

### Integration Tests
- ✅ CLI commands (test_cli.py - 8 tests)
- ✅ REST API endpoints (test_web.py - 36 tests)
- ✅ Authentication (test_auth.py - 14 tests)

### Manual Tests
- ✅ Full workflow with real hardware
- ✅ Power control with actual plugs
- ✅ Serial console with real SBC

## Appendix C: Documentation

### User Documentation
- ✅ README.md - Installation, quick start, CLI reference, API reference
- ✅ Hardware setup guide (HARDWARE_MAP.md)

### Developer Documentation
- ✅ Architecture overview (IMPLEMENTATION.md)
- ✅ Development rules (AGENT_RULES.md)
- ✅ Decision log (DECISIONS.md)

## Appendix D: Version History

| Version | Date | Changes |
|---------|------|---------|
| 0.1 | TBD | Initial implementation plan |

---

## Feature: Hardware Claims (Exclusive Access Coordination)

**Spec**: `docs/RESOLVED_SPEC_claims.md`
**Goal**: Allow AI agents and humans to reserve SBCs for extended periods,
preventing destructive interference between concurrent workflows.

### Phase A: Core claim tracking (MVP)

- ✅ Schema v3→v4 migration — `claims` + `claim_requests` tables,
  partial unique index on active claim per SBC, expiry index
- ✅ `Claim`, `ClaimRequest`, `ReleaseReason`, `SessionKind` dataclasses/enums
  in `core/models.py`
- ✅ Structured exception hierarchy (`ClaimConflict`, `ClaimNotFoundError`,
  `NotClaimantError`, `UnknownSBCError`)
- ✅ `ResourceManager` ops: `claim_sbc`, `release_claim`, `renew_claim`,
  `heartbeat_held_claim`, `get_active_claim`, `list_active_claims`,
  `list_claim_history`, `force_release_claim`, `expire_stale_claims`,
  `record_release_request`
- ✅ Concurrent-acquisition race handled: expire-stale sweep runs inside
  the acquisition transaction before INSERT
- ✅ `delete_sbc` refuses while claim is active (`force=True` overrides)
- ✅ `ClaimsConfig` section in `core/config.py` (enabled, durations,
  grace period, retention, require_agent_name)
- ✅ CLI: `labctl claim | release | renew | force-release | request-release`
- ✅ CLI: `labctl claims list | show <sbc> | history <sbc>`
- ✅ `labctl status` shows per-SBC claim holder and pending requests
- ✅ Unit tests (acquisition, conflict, expiry, heartbeat, renewal,
  force-release, delete-gating, history ordering)
- ✅ Integration tests for CLI commands

### Phase B: MCP integration

- ✅ MCP tools: `claim_sbc`, `release_sbc`, `renew_sbc_claim`, `list_claims`,
  `get_claim`, `request_sbc_release`, `force_release_sbc`
- ✅ MCP resources: `lab://claims`, `lab://claims/{sbc_name}`,
  `lab://claims/history/{sbc_name}`
- ✅ Session ID derivation: stdio `mcp-stdio:<pid>-<start_epoch>` (module-level)
- ✅ Claim enforcement via `_check_claim()` on 10 mutating MCP tools
  (power_on/off/cycle, serial_send, sdwire_to_host/dut, sdwire_update,
  flash_image, boot_test, remove_sbc)
- ✅ Heartbeat on every claimant tool call (via `_check_claim`)
- ✅ Tests: claim tools (round-trip, conflict, renew, force-release,
  request-release, resources, claim enforcement on power_on/remove_sbc)
- ⏸️ HTTP session ID via FastMCP `ctx.session_id` — deferred; HTTP uses
  `mcp-http:<pid>-<epoch>`, per authenticated user `…:<username>` (PR #16)

### Phase C: Expiry and dead-session handling

- ✅ MCP `atexit` handler releases claims held by this session on clean exit
- ✅ `release_dead_sessions()` checks `kill -0 <pid>` for mcp-stdio claims;
  dead PID + past grace → release as `session-lost` with audit log
- ✅ Background daemon thread in MCP server runs `expire_stale_claims` +
  `release_dead_sessions` every 30s
- ✅ `labctl claims expire` CLI command for cron/systemd-driven sweeps
- ✅ Grace period respected: dead sessions within grace not released
- ✅ Logging via `logger.info` for auto-release events + audit_log
- ✅ Tests: dead PID release, alive PID skip, CLI session skipped,
  grace period respected, atexit release, other-session ignored
- ⏸️ MCP HTTP session liveness (FastMCP session expiry) — deferred (the
  sweep checks the server process for `mcp-http` claims too)

### Phase D: Operator tooling

- ✅ Web REST API: `GET /api/claims`, `GET /api/claims/{sbc}`,
  `GET /api/claims/{sbc}/history`, `POST /api/claims/{sbc}` (claim),
  `POST .../release`, `.../renew`, `.../force-release`, `.../request-release`
- ✅ Dashboard claim badges on SBC cards (holder, remaining time, request warning)
- ✅ SBC detail page claim section with force-release button
- ✅ Claim request notifications surfaced as advisory text in MCP tool
  responses (`_claim_advisory()` appended to 10 gated tools on success)
- ✅ CSS for claim-badge, claim-section, claim-release-request
- ✅ Tests: 12 new (REST API CRUD, conflict, force-release, request,
  history, dashboard badge rendering, SBC detail claim section)

### Phase E: Polish

- ✅ `ClaimsConfig.validate()` — clamps invalid bounds (min/max/default/
  grace/prune_days) at load time with logged warnings
- ✅ `prune_released_claims(older_than_days)` — deletes released claim
  rows past retention threshold; wired into CLI `claims expire` and
  MCP background sweep
- ✅ `get_claim_metrics()` — aggregate totals by outcome + avg duration;
  exposed via `labctl claims stats` CLI and `lab://claims/metrics` MCP
  resource
- ✅ `AGENT_RULES.md` section 11: claim workflow, naming convention,
  duration guidelines
- ✅ `MCP_SERVER.md` updated with claims tools/resources tables
- ✅ Tests: config validation (7), prune (3), metrics (2)

---

## Release: Public PyPI release (`embedded-lab-control`)

**Goal**: Publish labctl on PyPI as `embedded-lab-control` (CLI stays
`labctl`). Phases: P0 installable/SDK, P1 safety, P2 release, P3 docs,
P4 showcase. The Phase 0 scratch list of out-of-scope findings was
folded into the 0.2.0 CHANGELOG section and removed; its open items
are issues #47-#52 or were already resolved (`actuator_probe` stays
annotated read-only by design: it writes only probe bookkeeping).

### Phase 0: Installable + mcp 2.x SDK

- ✅ Issue triage (#2, #3, #7, #9, #11) mapped to phases
- ✅ A1 Migrate `FastMCP` → `mcp.server.mcpserver.MCPServer`; pin
  `mcp>=2.2,<3`; 52 tools / 14 resources / 2 prompts unchanged
- ✅ A2 `ToolAnnotations` on every tool from one table
  (`_TOOL_ANNOTATION_TABLE`), with enforcement test
- ✅ A3 Serialize tool calls under mcp 2.x worker threads (D011)
- ✅ A4 Fix `labctl mcp --http PORT` ignoring PORT; add `--host`
  (default `127.0.0.1`)
- ✅ A5 `tests/unit/test_mcp_server.py` green (was 157 errors + 12 failures)
- ✅ B1 Package metadata: name, version (then `0.2.0.dev0`; single-sourced from
  `labctl.__version__`), author, URLs, SPDX license, 3.13 classifier
- ✅ B2 `sdwire` extra gated on Python ≥ 3.12; `sdwire_stub` test fixture
- ✅ B3 Fix Python 3.10 import crash in `labctl.sdwire` (`datetime.UTC`)
- ✅ B4 `python -m build` + `twine check --strict` clean; pipx wheel
  install + `labctl mcp` stdio handshake verified
- ✅ C0 Clear repo-wide lint debt (black/isort/flake8) and pin tool versions
- ✅ C1 GitHub Actions CI: 3.10–3.13 matrix, lint, pytest + coverage
  artifact, gitleaks over full history (`.gitleaks.toml` +
  `.gitleaksignore` for 4 reviewed false positives). Validated locally
  (actionlint, gitleaks, suite in a runner-like sandbox); first GitHub
  run happens on push.

### Phase 1: Safety

Decisions: D012.

- WS1 Quick hardening — merged (PR #13, 5 review rounds)
  - ✅ Web `SECRET_KEY`: random per process when not configured (was the
    constant `labctl-dev-key`, which signs the CSRF-bearing session)
  - ✅ `sdwire_ls`/`sdwire_cat`/`sdwire_info` side-effect free: host-side
    card read in place; DUT-side card switched only when the board is known
    OFF, else refuse (`power_unknown`/`powered_on`). Re-annotated read-only
  - ✅ #3 MCP session liveness checks process start time vs the session
    epoch, so a recycled PID doesn't count as the original session
  - ✅ Pre-rebase commit SHAs in `STATUS.md` / Phase 0 notes
- WS2 Host path allowlist — merged (PR #14, 9 review rounds)
  - ✅ `mcp.allowed_read_paths` / `mcp.allowed_write_paths` (deny-all default)
  - ✅ Enforce in `flash_image`, `sdwire_update`, `boot_test`
    (resolve symlinks and `..` before checking; refuse before any hardware
    action)
  - ✅ Open at check time without following symlinks
    (`labctl/core/safe_open.py`), refuse FIFOs/non-regular files, do all
    I/O by descriptor; raw images streamed into `sudo dd` (review hardening)
  - ✅ Install script creates `/var/lib/labctl/{images,output}` and the
    example config allowlists them; update script creates missing dirs and
    prints the config to add (never edits config)
- WS3 Operation classification + destructive confirmation (#7) — merged
  (PR #15, 5 review rounds)
  - ✅ Review follow-ups from #14: precise open-error messages, NUL-byte
    host paths refused cleanly
  - ✅ Classify every CLI command and MCP tool; docs table
    (`docs/OPERATIONS.md`, kept in sync by tests/unit/test_operations_doc.py)
  - ✅ Two-step confirmation tokens for destructive MCP tools
    (23 tools, from the annotation table; `mcp.confirm_destructive`,
    `mcp.confirm_exempt`)
  - ✅ CLI `--dry-run` for flash/update/power-cycle; `--yes` on all 19
    destructive commands that lacked it, asking only on a terminal
- WS4 MCP HTTP authentication — merged (PR #16, 6 review rounds; gitleaks
  fixture false positives fixed in PR #17)
  - ✅ Bearer auth backed by web users' API keys (SDK `token_verifier`;
    keys re-read per request; sessions bound to the user; audit records it)
  - ✅ Refuse non-loopback `--host` (or non-loopback allowed Host/Origin
    names) without auth, and auth without any key
  - ✅ Per-user claim identity over authenticated HTTP
  - ✅ Configurable allowed `Host`/`Origin` headers (`mcp.allowed_hosts`,
    `mcp.allowed_origins`) on top of the loopback names
  - ✅ Review follow-ups from #15: confirm tokens bound to the
    authenticated user; accurate error for an output dir that is a file
- WS5 Wrap-up — merged (PR #18)
  - ✅ Security overview in `docs/MCP_SERVER.md` (controls table, known
    limits, deployment checklist); README safety note and doc links
  - ✅ `SECURITY.md` (private vulnerability reporting)
  - ✅ `labctl mcp --check` (startup checks without serving);
    `scripts/update.sh` shows `labctl-mcp`'s journal since the restart
    (auth mode, warnings) and the log of any service that failed
  - ✅ Install/update scripts: service config and `images`/`output` handled
    via `labctl.core.admin_files` (no symlink/hard-link following as root)
  - ⏸️ Remaining by-path root operations under `/var/lib/labctl`
    (`chown -R`, `mkdir -p`, drift `cmp`, allowlist read): #19
  - ✅ Deploy Phase 1 to tarrasque (allowlist config, client heads-up);
    everything through PR #37 deployed 2026-10-29
- Claim enforcement on every surface (D013), three PRs
  - ✅ Part 1: core + MCP — roles, claim owners (schema v9),
    `claims.require_claim`, config tools and shared hardware checked
    (PR #22)
  - ✅ Part 2: CLI — board-changing commands refuse on another user's
    claim; `--override-claim` (logged)
  - ✅ Part 3: web UI / REST — 409 `sbc_claimed`, REST roles and
    `require_claim`, owners on REST claims, #21
- ✅ Image uploads over MCP HTTP + MCP TLS (D014): `PUT /images/<name>`
  into `mcp.upload_dir`, bare image names in tools, `list_images` /
  `delete_image`, uploader-or-operator replace/delete (schema v10),
  `labctl mcp --cert/--key`

### Phase 2: Release

First public version: 0.2.0 (then 0.2.1, 0.3.0). Release process: `docs/RELEASING.md`.

- PR E: release prep
  - ✅ Lab-specific files removed (`config/udev/99-lab-serial.rules`,
    `config/udev/port-mapping.yaml`, `config/ser2net/labctl-ser2net.yaml`;
    placeholder paths in `port-mapping.yaml.example`); `install-udev.sh`
    takes the rules file as an argument and refuses non-rules;
    `docs/HARDWARE_MAP.md` rewritten as a generic guide to mapping USB
    serial adapters
  - ✅ `MANIFEST.in`: sdist carries tests, config, docs, scripts, skills,
    `CHANGELOG.md`, `SECURITY.md`; wheel stays code-only
  - ✅ Friendly "install the extra" errors for `web` (incl. `labctl
    user`), `mcp`, `kasa`, `sdwire` (with the Python 3.12 note) and
    `actuators` (`labctl/extras.py`); only the extra's own package
    counts as missing
  - ✅ README: PyPI install (pipx/pip), what each extra enables, Python
    version notes
  - ✅ CI runs on pushes to `main`, on pull requests (no double runs)
    and by hand (`workflow_dispatch`)
- PR F: publish
  - ✅ Trusted-publishing workflow (`.github/workflows/release.yml`): a
    `v*` tag runs the CI gates (`ci.yml` via `workflow_call`), builds
    and checks once (tag = `v` + `labctl.__version__`, CHANGELOG section,
    `twine check --strict`), publishes to TestPyPI, then to PyPI behind
    the protected `pypi` environment, and creates the GitHub Release;
    `docs/RELEASING.md` covers setup and steps
  - ✅ Version 0.2.0 + CHANGELOG release section (summary, upgrade
    notes, packager note); Phase 0 scratch list folded in and removed
- ✅ Publish to TestPyPI, then PyPI (user): 0.2.0 published 2026-10-31
  with its GitHub Release; 0.2.1 (README Features list #53, #51, #49) prepared
- ✅ sudoers gap (#47, after the release): the SDWire `sudo` commands (`dd`, `mount`, `umount`,
  `sync`, `partprobe`, `parted`, `blkid`) are not in the rule
  `install-services.sh` writes (the README documents a manual per-user
  rule). Decided 2026-10-31: keep it manual; the scripts should detect a
  missing rule and print it (#47). Done: `scripts/check-sdwire-sudo.sh`,
  called by `install-services.sh` and `update.sh`

## Feature: Actuators (USB relays + per-target bindings)

**Spec**: `docs/SPEC_actuators.md`

- ✅ Schema v8: `actuators`, `actuator_channels`, `bindings` (PR #4)
- ✅ `lcus1_serial` driver, mock driver, `RelayDriver` ABC with
  `WriteOutcome` / side-effect-free probe (PR #4)
- ✅ CLI `actuator add/list/probe/set/remove`, `bind`/`unbind`,
  `bindings list/actuate/release/press/status`,
  `enter-recovery`/`exit-recovery`; matching MCP tools, with
  `actuator_add/remove/set` behind `mcp.allow_admin_actuator_ops` (PR #4)
- ✅ Monitor-daemon start-up safe drive gated by `desired_state` (PR #4)
- ✅ Relay open failures reported as one error line with a group hint;
  relays checked before a cycle powers off (PR #35)
- ✅ `pre_power` bindings applied on every power-on path (CLI, MCP, web,
  REST, boot-test, post-flash reboots, recovery), including boards sharing
  the outlet; relays checked before switching (#36, PR #37)
- ⏸️ Phase 8 live hardware validation on a Jetson Orin Nano + LCUS-1
- ⏸️ `post_power` phase (new bindings refused; stored ones shown inactive), relay probes in health
  checks, other drivers, web UI

## Fixes after Phase 1 WS4 (PRs #24–#40)

- ✅ #24, #25 Claim enforcement parts 2/3 (CLI; web UI / REST)
- ✅ #26 Image uploads over MCP HTTP + MCP TLS (schema v10)
- ✅ #27 Config example comments for roles and claims
- ✅ #28 Tests isolated from the machine's real config and database;
  schema v11 repairs a pre-release `images` table
- ✅ #29 `labctl mcp --http` waits for a busy port; `update.sh` waits
  through systemd auto-restarts
- ✅ #30 Kasa KLAP v2 on IOT devices (python-kasa ≥ 0.12 on 3.11+)
- ✅ #31 KLAP-discovered Kasa strips re-typed so outlets work
- ✅ #32 `list_images` guidance for stdio sessions
- ✅ #34 MCP `serial_send` `keys` / `data_hex`
- ✅ #35, #37 Actuator fixes (see Feature: Actuators)
- ✅ #39 Docs, README, CLI help and MCP descriptions audited against the
  code
- ✅ #40 SD card never switched away from a board that may be running
  (closes #23); strict `allow_admin_actuator_ops`; stored cycle delay
  range-checked; udev rules `root:dialout 0660`
- ✅ #41 Code gaps from the audit (#42 safety part, #43 behaviour part).
  Behaviour part:
  `serial.base_tcp_port` (`ser2net generate --install` saves missing TCP
  ports with it), `ser2net.config_file` honoured by `--install` (atomic
  where possible), `health.status_retention_days` pruning (keeps what uptime needs; 0 keeps all; schema v12
  index), `claims.require_agent_name` enforced (no shared name over
  unauthenticated HTTP), MCP `claim_sbc` duration default from config, `post_power`
  refused, `ports --all`, unused proxy/health keys removed, no-terminal
  prompts need `--yes`, group-writable `/var/lib/labctl/db`, REST power
  400 for a bad `action`
- ✅ #75 `kasa` extra installs `tzdata` on Python 3.10; a missing time
  zone fails at once naming the install command
- ✅ #76 python-kasa's IOT `Time` refresh falls back to UTC when the
  device's zone can't be loaded, for releases that don't themselves
  (before 0.11; detected, not by version), so Kasa control works without
  the zone's data; logged once per device and zone
- ✅ #73 Claims kept for an MCP session (schema v15 `claims.hold`):
  `claim_sbc(hold="session")`, heartbeated by the stdio server process
  (stopped once the client is gone) or by each HTTP tool call, expiring
  after `claims.session_timeout_minutes`; `claim_status` /
  `claim_warnings` as a second content block in MCP tool results (expiry
  within 10 min, lapses within 24 h); `require_claim` refusals name the caller's lapsed claim; CLI,
  web and skill updated. Renew on use was already in place
  (`check_claim` heartbeats the holder's claim)
- ✅ #78 Large SD card files: `sdwire_cat` `offset`/`length` (CLI
  `--offset`/`--length`), new `sdwire_hash` / `labctl sdwire hash`
  (sha256, sha1, sha512, md5, crc32; whole file or a range, chunked on the
  host), and `mcp.max_read_mb` (default 4 MiB of encoded content)
  capping one `sdwire_cat` result (a larger `max_bytes` is lowered to
  it; a larger `length` is refused before the card is switched)
- ✅ #71 A card write can always be stopped (D022): `flash_image` /
  `sdwire flash` feed `sudo -n dd` through labctl's own pipe (xz/gzip
  as labctl's children), stop on a timeout (scaled to the image;
  `--timeout`/`timeout`), a stall (90 s with no progress;
  `--stall-timeout`/`stall_timeout`), an error or Ctrl-C by closing dd's
  input and having sudo relay SIGTERM (no new sudo commands), and report
  "timed out ... and was stopped", "stalled ... and was stopped" or
  "could not be confirmed stopped: the card may still be being written".
  Unconfirmed writers are reaped in the background, with the card
  refused for switching and the caller's claim renewed until they exit;
  no `sync` after dd; the update-files `sync` bounded (120 s)
- ✅ #114, #115, #116 Strict MCP and claim arguments (D023): MCP text
  arguments are plain `str` and arrive as sent, booleans are strict, a
  test enforces both; claim text with no UTF-8 form is refused
  (`invalid_claim_text`) on MCP, CLI and REST
- ✅ #104 Kasa calls are bounded (D024): 8 s an attempt, 18 s a call, on
  a thread of its own that can't hold the caller; a timed-out switch is
  read, not repeated, and reported as unknown unless it worked; one
  unresponsive outlet no longer stalls the poller's others
- ✅ #138 MCP servers on an old build (D026): build identity from the
  install's `RECORD`, a `server_outdated` notice in every tool result,
  `labctl mcp ps` with `--stop-stale`, a warning at the end of `update.sh`
- ✅ #141 A power-on waits out the outlet's cycle delay since its last
  power-off (schema v19, D027): every power-on path waits and says how
  long; every power-off path records the off (failed ones too) in
  `outlet_switches`, so it survives a restart; `--no-wait` (CLI, reason
  optional) and `no_wait` with a required `reason` (MCP, REST), recorded
  in the activity stream with what was left
- ✅ #38 One board-level power API (D036): `BoardPower` and its
  `PowerOutcome` behind the CLI, MCP, REST and web, held to by a test; a
  lock per outlet keeps cycles by different processes from overlapping
- Long hardware runs (joint design: the comment on #128):
  - ✅ #128 `boot_test` `stop_on_failure` / `--stop-on-failure`
  - ✅ #134 progress for long MCP calls, idle timeouts settable and
    documented (D028)
  - ✅ #133 console capture straight to a file, across power cycles (D029)
  - ✅ #137 item 4: background boot tests with a handle to poll (D030)
- Device custody (spec #84):
  - ✅ #85 Phase 1 (schema v16, D016): `claim_sbc` / `labctl claim` /
    `POST /api/claims/<sbc>` report `custody` (activity since your last
    release: holders, release statements, actions outside claims,
    fingerprint, warnings); release statements on every surface with the
    recorded `observed` state; MCP `get_custody`, `labctl custody`,
    `GET /api/claims/<sbc>/custody`; self-asserted `custody_id` with one
    identity rule on every surface; shared-hardware actions recorded on
    every sharing board; server exit ends MCP claims as `session-lost`.
    Informative only, never blocks
  - ✅ #86 Phase 2 (schema v18, D018): `record_change` / `labctl
    record-change` / `POST /api/claims/<sbc>/changes` (append-only,
    fixed categories, on the caller's own claim), declared changes under
    each holder in the custody block and `get_custody`; the agent
    guidance in the MCP instructions, the deploy-and-test skill and the
    agents guide; per-SBC `custody_ack_required` (MCP `update_sbc`,
    `labctl edit`, REST, web edit form) refusing a claim after a
    `functional: no` release without `acknowledge_nonfunctional`
    (`nonfunctional_unacknowledged`, audited), and the board page's
    "last released not functional" state. No web acknowledgement step:
    the web UI has no claim flow
  - ✅ #87 Phase 3 (D019): the SBC detail page's custody timeline, a
    history table with a row per holder and its details underneath
    (stacked blocks with labels under 900 px)
    (every holder in the history labctl keeps, release statements,
    recorded state at release, declared changes, actions during and
    between holders, last fingerprint, "history incomplete before"),
    from `get_custody(..., board_history=True)`; full blocks gain
    `actions_by_period`; badges on the dashboard and detail page (plus a
    quiet "Ack required" indicator on the dashboard) from
    one batched `custody_status` lookup (the last release statement, the
    custody warning's rule and Phase 2's acknowledgement condition)
  - ✅ #98, #101 Robustness: the same SDWire assigned again keeps the
    card history, unreadable activity times count at an unknown time, a
    relay driver's close error after a good write is logged, and a claim
    renewed after an MCP HTTP restart is the caller's own (D025)
  - ⏸️ #88 Deferred: post-release health check and serial capture
- Power readings (#94, D017):
  - ✅ Part 1: `PowerMeter` interface and `PowerReading`; Kasa meters
    (HS300 outlets, KP115: sysinfo `feature` and a direct
    `emeter.get_realtime`; SMART devices such as the EP25: python-kasa's
    Energy module); MCP
    `power_read`, `labctl power read`, `GET /api/sbcs/<name>/power/reading`
    with `server_time` and `outlet_shared_with`; hardware test script
    `scripts/power-meter-spike.py`
  - ✅ Part 2: the monitor daemon's power poller (one session per
    device, a 5 s baseline per outlet, `power_watch` raising one to 3 Hz,
    a per-device query budget), readings kept in SQLite (schema v17,
    7 days), MCP `power_samples(sbc, since, until)` with trapezoidal
    energy, coverage and gaps, a heartbeat for the `no_poller` error, and
    `power_watch` recorded off custody's list
  - ✅ Part 3: `labctl power samples` / `watch` / `measure`, REST
    `GET /sbcs/<name>/power/samples`, `POST /sbcs/<name>/power/watch`,
    `GET /power/latest`, dashboard and board-page watts from the stored
    readings (`latest_power`), accuracy notes
  - ✅ 30-minute soak at the chosen poll rate with power cycles on the
    other outlets (2026-12-08, default rates, outlet 2 watched, outlet 6
    switched 28 times: no switch failures, no poller errors, no gap over
    15 s)
- ☐ #2 Long calls keep the caller's claim alive (not merged yet):
  `ClaimKeepalive` (`labctl/core/claim_keepalive.py`) heartbeats a claim
  the caller already holds during MCP `boot_test`, `serial_capture`,
  `sdwire_update`, `flash_image` and CLI `boot-test`; boot tests stop
  between runs once it is lost or someone else claims the board, and
  card writes skip the reboot then. The `/deploy-and-test` skill claims
  after the build, sizes the claim, renews it and releases it on every
  path
