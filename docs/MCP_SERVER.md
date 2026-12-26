# MCP Server Documentation

The labctl MCP (Model Context Protocol) server exposes lab management capabilities
to AI assistants like Claude Desktop and Claude Code. It provides resources for
reading lab state, tools for performing actions, and prompts for guided workflows.

## Architecture

The MCP server (`src/labctl/mcp_server.py`) is a thin wrapper around the existing
`ResourceManager`, `PowerController`, and `HealthChecker`. No business logic is
duplicated — all operations go through the same code paths as the CLI and web API.

```
AI Assistant (Claude Desktop / Claude Code)
    │
    │  JSON-RPC over stdio (or HTTP)
    ▼
┌──────────────────────────────┐
│  labctl MCP Server           │
│  (mcp SDK 2.x MCPServer)     │
│                              │
│  Resources ──► read-only     │
│  Tools ──────► mutations     │
│  Prompts ────► workflows     │
└──────────┬───────────────────┘
           │
           ▼
┌──────────────────────────────┐
│  ResourceManager / Power /   │
│  HealthChecker               │
│  (same as CLI + web)         │
└──────────┬───────────────────┘
           │
           ▼
┌──────────────────────────────┐
│  SQLite DB / Kasa / Tasmota  │
│  / Shelly / ser2net / ping   │
└──────────────────────────────┘
```

## Installation

The MCP server requires the `mcp` optional dependency:

```bash
# From a checkout of this repository:
pip install '.[mcp]'

# In the production venv:
sudo /opt/labctl/venv/bin/pip install /path/to/Embedded-Lab-Control[mcp]
```

Or install from PyPI: `pip install 'embedded-lab-control[mcp]'`.

## Starting the Server

### stdio transport (default — for Claude Desktop / Claude Code)

```bash
labctl mcp
```

The server communicates via JSON-RPC over stdin/stdout. This is the standard
transport for local MCP tool integrations.

**Important:** In stdio mode, nothing should be written to stdout except
JSON-RPC messages. All logging goes to stderr.

### HTTP transport (for remote access)

```bash
labctl mcp --http 8080                  # binds 127.0.0.1:8080 (default)
labctl mcp --http 8080 --host 0.0.0.0   # all interfaces — requires auth
labctl mcp --http 8080 --host 0.0.0.0 --cert cert.pem --key key.pem  # HTTPS
```

Uses the Streamable HTTP transport (endpoint `/mcp`) on the specified port.
Useful for multi-client scenarios or accessing the lab from a different machine.
The same port also takes image uploads (`PUT /images/<name>`, see
[Uploading images](#uploading-images)).

#### Authentication

HTTP authentication uses the same users and API keys as the web REST API
(D012): when `auth.enabled` is `true`, every request must carry
`Authorization: Bearer <api_key>` for a user in `auth.users`, otherwise it
gets `401`. Generate a key with `labctl user generate-key` and put it in
that user's `api_key`.

- Keys are re-read from the server's config file on every request, so
  removing or rotating a key takes effect without restarting the server;
  while that file doesn't load (e.g. saved mid-edit), every key is
  refused.
- Each MCP session belongs to the user who opened it; another user's key
  can't drive it, and destructive-tool `confirm_token`s are only valid for
  (and only consumed by) the user they were issued to.
- Each user is a separate claimant: one user's claim blocks another's
  mutating calls, and the default agent name is the username. Claims
  record the username as their **owner**, so the same user's other
  sessions (and the same user after a server restart) count as the
  claimant; audit entries record `mcp-http:<server process>:<username>`.
- Each user has a **role** (`auth.users[].role`): `operator` (the default
  when unset) or `agent`; any other value counts as `agent`, with a
  warning. Only operators may `force_release_sbc`; agents
  get `"error": "not_operator"` and can only `request_sbc_release`.
  The web UI and REST API apply the same roles and owners (see
  [OPERATIONS.md](OPERATIONS.md#web-ui-and-rest-api)).
- The server **refuses to start** without auth on a non-loopback `--host`,
  or when `mcp.allowed_hosts` / `allowed_origins` accept a non-loopback
  name (a reverse proxy). It can't detect a proxy that forwards
  `Host: 127.0.0.1` (nginx's default `proxy_pass` behaviour), so **always
  enable auth before putting a proxy in front**. It also refuses
  `auth.enabled: true` when no user has both an `api_key` and a username
  (quote numeric usernames in YAML).
- It also refuses to start over HTTP if a config file it should read
  can't be loaded (e.g. a YAML typo): running on another file or on
  built-in defaults could silently drop the authentication you enabled.
  That includes `/etc/labctl/config.yaml` being unreadable to you (it is
  `640 root:labctl`): run as a member of the `labctl` group, or pass
  `-c` with a config you can read.
- A running server (either transport) keeps the configuration it started
  with: database, allowlists, confirmation, actuator gate, Kasa and health
  settings. **Restart it to apply config changes** (`scripts/update.sh`
  restarts the services). Only API keys are re-read, from that same file,
  on every request.
- Without auth (the default), it listens on loopback only, all clients
  share one claimant identity, and anyone who can connect locally can call
  every tool. Every HTTP start prints its mode (`MCP HTTP: API keys
  required` / `MCP HTTP: no authentication (loopback only)`).
- `labctl mcp --http PORT [--host ADDR] --check` runs these startup checks
  (the same code the server runs before serving) and exits: it prints
  `auth: required` / `auth: none` (or `n/a` without `--http`) and the
  config file it loaded, plus any startup warnings, whatever `log_level`
  says. It exits with status 1 if the server would refuse to
  start, or if a config file it would read is unusable: unparseable,
  unreadable, or, when named by `LABCTL_CONFIG` (exclusive or not),
  missing. (A `-c FILE` that is missing or unreadable is rejected by the
  CLI itself, exit status 2.) Over HTTP
  the server then refuses to start (falling back could drop the intended
  authentication); over stdio it starts on the next file in the search
  order or on built-in defaults, logging a warning.

#### Host header checks

The server rejects requests whose `Host` header it doesn't expect with
`421 Misdirected Request` (DNS-rebinding protection). Bound to loopback it
accepts `127.0.0.1`, `localhost` and `[::1]` on any port. A reverse proxy
that forwards its public name needs that name added:

```yaml
mcp:
  allowed_hosts: ["lab.example.com", "lab.example.com:*"]  # name:* = any port
  allowed_origins: ["https://lab.example.com"]             # browser clients
```

Accepting a non-loopback name requires auth (see above). On a non-loopback
bind, `Host` and `Origin` are checked only when `allowed_hosts` is set (a
warning is logged otherwise, also noting an `allowed_origins` that is
therefore ignored); API keys are required there regardless.

For remote access, either tunnel (`ssh -L 8080:127.0.0.1:8080 tarrasque`),
put a TLS-terminating reverse proxy in front of the loopback server, or
bind a reachable address with auth enabled and TLS on.

#### TLS

`--cert`/`--key` (or `mcp.cert_file`/`mcp.key_file` in the config; the
flags take precedence) serve HTTPS. Both are needed; the server refuses to
start with only one, with a file it can't read, or with a certificate and
key that don't load as a pair. Without TLS the server
speaks plain HTTP, so API keys and uploads cross the network in clear text,
and a non-loopback bind without TLS logs a warning at startup. The web
server's certificate (`web.cert_file`/`key_file`) can be reused; the
service user (`labctl`) must be able to read both files.

```yaml
mcp:
  cert_file: /etc/labctl/tls/cert.pem
  key_file: /etc/labctl/tls/key.pem
```

Clients then use `https://` URLs. Node-based clients (Claude Code) reject
a self-signed certificate unless they are told to trust it:
`NODE_EXTRA_CA_CERTS=/path/to/cert.pem claude`. `labctl mcp --http PORT
--check` prints the `tls:` and `uploads:` settings it would use.

### Running as a systemd service

A service file is provided for running the MCP server as a persistent HTTP service:

```bash
# Install (included in install-services.sh but not enabled by default)
sudo cp config/systemd/labctl-mcp.service /etc/systemd/system/
sudo systemctl daemon-reload

# Enable and start
sudo systemctl enable --now labctl-mcp

# Check status
systemctl status labctl-mcp
journalctl -u labctl-mcp -f
```

The service runs on `127.0.0.1:8080` by default. To change the port or add
`--host`, use a drop-in (`sudo systemctl edit labctl-mcp`) that clears and
replaces `ExecStart=`; don't edit the unit file itself, since
`scripts/update.sh` reinstalls it on every update (drop-ins are kept). (Before 0.2.0 the
port argument was ignored and the server silently bound `127.0.0.1:8000`.)

Remote clients connect via HTTP (through a tunnel, a proxy, or `--host`
set to a reachable address), sending their API key when auth is enabled:

```json
{
  "mcpServers": {
    "labctl": {
      "type": "http",
      "url": "http://127.0.0.1:8080/mcp",
      "headers": { "Authorization": "Bearer <api_key>" }
    }
  }
}
```

### After an update

A server keeps running the labctl it started with. `scripts/update.sh`
restarts the HTTP service, but a stdio server belongs to its client session
and stays on the old code until that session reconnects (#138, D026).

**The notice.** A server checks, at most every 5 seconds, whether the
installed build is still the one it loaded. If not, every tool result has
`server_outdated` in its second content block (and in `claim_notices` in
the structured result; `sdwire_cat`, which has none, only in the block),
whether or not the caller has claims. Nothing is refused. What to do:

- **stdio**: finish the step you are in, release your claims (they don't
  carry over to a new server), reconnect labctl (`/mcp` in Claude Code) or
  start a new session, and claim again.
- **HTTP**: the service wasn't restarted, or its restart failed (during an
  update the notice can show for a moment). Reconnecting doesn't help; the
  operator runs `sudo systemctl restart labctl-mcp`.

A build is one install, so reinstalling the same code counts as an update.
A server run from a source tree (`PYTHONPATH=src`, an editable install)
has no build and never shows the notice.

**The list.** `labctl mcp ps [--json]` shows the `labctl mcp` processes on
the host: PID, user, start time, transport, session ID, the claims it
holds, and whether it runs the installed build:

| BUILD | Meaning |
|---|---|
| `current` | Runs the installed build |
| `old` | Runs a build that has been replaced |
| `source` | Runs from a source tree: nothing to compare |
| `unknown` | Its build can't be told, and the line below says why: no record (it was started by a labctl from before #138, or had nowhere to write one), or another user's |

Each server records its build at start in `/run/user/<uid>/labctl-mcp/`,
or `/run/labctl-mcp/` for the service; `LABCTL_RUNTIME_DIR` replaces both,
for the servers and for `ps`. A server writes its record again within 30 s
if it disappears (logind removes `/run/user/<uid>` at the last logout,
unless lingering is on); until you log in again there is none. Only root sees the builds of other users'
stdio servers.

Where `/proc` is mounted with `hidepid`, you see only your own processes:
the list then leaves out other users' servers, the HTTP service among them,
and says so (`other_users_hidden` in `--json`). `sudo labctl mcp ps` lists
all of them. `ps` only reads the database for the claims, as root too: it
never migrates or writes it, and leaves the claims out if its schema isn't
the one this labctl reads.

**Stopping old ones.** `labctl mcp ps --stop-stale` stops your own stdio
servers on an old build (SIGTERM), after showing them with their claims and
asking (`--yes` to skip; required without a terminal). It never stops an
HTTP server, an `unknown` one or another user's. The session loses labctl
until it reconnects, and a call in progress is cut off where it is:
a power cycle can leave the board off, a relay can stay switched, and a card
being written is left incomplete, so check the board. The server's claims
are not released at once: each stands until its deadline (a session claim:
`claims.session_timeout_minutes` after its last heartbeat), unless you run
`labctl force-release`.

### Direct Python invocation

```bash
python -m labctl.mcp_server
```

## Client Configuration

### Claude Code

Over HTTP, with one labctl user and API key per agent so claims keep
agents apart: see [Connecting Claude Code agents](CLAUDE_CODE_AGENTS.md)
(manual `claude mcp add`, and a streamlined per-agent launcher).

For a single local agent over stdio (no key; it runs as you):

```bash
claude mcp add labctl -- /opt/labctl/venv/bin/labctl -c /etc/labctl/config.yaml mcp
```

Reading `/etc/labctl/config.yaml` requires membership in the `labctl`
group; with a config of your own, pass that to `-c` instead.

### Claude Desktop

Add to the Claude Desktop configuration file:

**macOS:** `~/Library/Application Support/Claude/claude_desktop_config.json`
**Linux:** `~/.config/Claude/claude_desktop_config.json`
**Windows:** `%APPDATA%\Claude\claude_desktop_config.json`

```json
{
  "mcpServers": {
    "labctl": {
      "command": "/opt/labctl/venv/bin/labctl",
      "args": ["-c", "/etc/labctl/config.yaml", "mcp"]
    }
  }
}
```

## Resources (Read-Only Data)

Resources provide read-only access to lab state. The AI assistant reads these
to understand the current state before taking action.

### Static Resources

| URI | Description |
|-----|-------------|
| `lab://sbcs` | All SBCs with status, project, IP, serial ports, network, and power plug info |
| `lab://serial-devices` | All registered USB-serial adapters with vendor/model info |
| `lab://ports` | All serial port assignments with aliases, SBC mappings, and TCP ports |
| `lab://sdwire-devices` | All registered SDWire SD card multiplexer devices with assignments |
| `lab://status` | Dashboard-style overview — all SBCs with live power state queries |
| `lab://claims` | All active claims across the lab |
| `lab://claims/metrics` | Aggregate claim statistics (totals by outcome, avg duration) |
| `lab://activity/recent` | Last 50 activity events across the lab |

### Template Resources (parameterized)

| URI | Parameters | Description |
|-----|------------|-------------|
| `lab://sbcs/{sbc_name}` | SBC name | Full details for one SBC |
| `lab://power/{sbc_name}` | SBC name | Live power state query (on/off/unknown) |
| `lab://health/{sbc_name}` | SBC name | Live health check (ping, serial, power) |
| `lab://claims/{sbc_name}` | SBC name | Current claim on an SBC |
| `lab://claims/history/{sbc_name}` | SBC name | Past (released) claims for an SBC (last 20) |
| `lab://activity/{sbc_name}` | SBC name | Last 50 activity events for one SBC |

### Resource Output Format

All resources return JSON. Example for `lab://sbcs/{sbc_name}`:

```json
{
  "name": "jetson-nano-2",
  "project": "SLM-OS",
  "description": "Jetson Nano for ML inference",
  "ssh_user": "root",
  "status": "online",
  "primary_ip": "192.168.4.101",
  "serial_ports": [
    {
      "type": "console",
      "device": "/dev/lab/port-1",
      "alias": "jetson-console",
      "tcp_port": 4000,
      "baud_rate": 115200,
      "serial_device": "port-1"
    }
  ],
  "network_addresses": [
    {
      "type": "ethernet",
      "ip": "192.168.4.101",
      "mac": "00:11:22:33:44:55",
      "hostname": "jetson-nano-2"
    }
  ],
  "power_plug": {
    "type": "kasa",
    "address": "192.168.4.140",
    "index": 1
  }
}
```

## Tools (Actions)

Tools perform mutations — the AI assistant calls these to take action.

### Power Control

| Tool | Parameters | Description |
|------|------------|-------------|
| `power_on` | `sbc_name`, `no_wait` (bool, default false), `reason` (required with `no_wait`) | Turn on power to an SBC, after setting its `pre_power` relay bindings. If labctl switched the outlet off less than its cycle delay ago (the delay `power_cycle` uses), it first waits for the rest, and the result says how long. `no_wait` skips that; it is refused without a `reason`, which goes in the activity stream with how much of the delay was left (#141) |
| `power_off` | `sbc_name` | Turn off power to an SBC |
| `power_cycle` | `sbc_name`, `delay` (seconds, 0-86400; default the board's minimum, see below) | Power cycle (off, wait, set `pre_power` bindings, on); refuses before power-off if a relay can't be opened. Each board's minimum is its stored cycle delay, or 3.0 without one; boards sharing the outlet are cycled too, so the largest of their minimums is the default and the minimum: a smaller `delay` is raised to it, and the result names the board it came from |

Power tools switch the plug outlet, so boards sharing the SBC's outlet are
switched too, and a claim someone else holds on one of them refuses the
call. `power_on` and `power_cycle` also check and set those boards'
`pre_power` relays.

On a Kasa plug, `power_on` and `power_off` take at most 18 s and
`power_cycle` two of those plus its delay (39 s at the default 3 s), once
any other hardware tool call has finished (D024). A `power_on` soon after
a power-off adds what is left of the cycle delay (D027), so with long
stored delays (say 45 s) either call can run past the 60 s that MCP
clients commonly allow; the board still comes on, and the activity stream
has the outcome. An error that says the
outcome is unknown means the switch command was sent but not confirmed:
it gives the state the outlet read afterwards, which may still change.
Read `lab://power/{sbc_name}` before switching again.

### Power Readings

| Tool | Parameters | Description |
|------|------------|-------------|
| `power_read` | `sbc_name` | Read-only. One reading from the board's plug outlet meter: `watts`, `volts`, `amps`, `outlet_on`, `measured_at`, `server_time`, `plug` (`type`, `address`, `index`), and `outlet_shared_with` when other boards share the outlet |
| `power_samples` | `sbc_name`, `since`, `until`?, `include_samples`?, `max_samples`? | Read-only. The board's stored readings over a window (at most 7 days): `energy_joules`, `mean_watts`, `min_watts`, `max_watts`, `sample_count`, `coverage`, `gaps`, `server_time`, `poller`; with `include_samples`, the readings as `{at, watts}` points |
| `power_watch` | `sbc_name`, `minutes`? (10; 0 stops) | Sample the board's outlet at `power_sampling.watch_hz` (3 Hz) instead of every 5 s, for a while; recorded in the activity stream |

`power_read` never refuses for a claim (it keeps your own claim alive and
carries its claim notices, like any call on the board) and records no
activity. Errors are JSON with `error`: `sbc_not_found`, `no_power_plug`,
`not_metering` (labctl can't read this plug type, or the device has no
energy meter), `missing_extra` (the plug's library, e.g. the `[kasa]`
extra, isn't installed on the server), `read_failed` (the plug didn't
answer, or refused) or `internal_error` (a fault in labctl itself, such as
the database). `labctl power read --json` and the
REST endpoint use the same codes.

What the numbers mean:

- **At the wall.** The outlet's meter sees the board, its power supply and
  that supply's loss, plus any other board on the outlet. Expect more than
  an on-board rail sensor (`tegrastats` on a Jetson) reports, and compare
  the two as a ratio, not for equality.
- **Watts is real power.** With the supply's power factor, `volts × amps`
  is not `watts`; use `watts`.
- **Kasa HS300.** Readings refresh about 3 times a second (measured
  2026-12-07); a steady 6 W load read within about ±0.07 W. Loads under a
  few watts are noisier. The strip's cumulative energy counter is whole
  watt-hours, too coarse for benchmarks, and isn't reported.
- **Clock.** `measured_at` and `server_time` are labctl's clock. To bracket
  a workload, call `power_read` just before it and just after it and use
  those `server_time` values, not your own machine's clock, which may
  differ from labctl's.

Each `power_read` connects to the plug once, as a switch does. Unlike the
other tools it doesn't take the server's hardware lock (D017): it changes
nothing, so it doesn't wait for another MCP hardware call on another board
(a `boot_test` or `flash_image` can take minutes), and its `server_time`
isn't skewed by one. It does wait for switching on the same strip by
this MCP server, through the strip's lock. That lock is per process: a
switch from the CLI, web UI or daemon can still overlap a read, as
switches from two processes can overlap each other today. On a Kasa IOT device
(HS300, KP115), after discovery and a fresh KLAP handshake (what a
switch costs too), it sends two queries: the sysinfo (always queried: the HS300's discovery
reply lists its outlets by short ids it refuses in a request) and the one
outlet's realtime reading (about 0.3–1 s in all on the lab's HS300), not the full device update, which costs a strip a
request per outlet plus usage statistics. Because each read connects
afresh, it is for spot checks: don't poll `power_read` in a loop (each
call adds handshakes to the load switching shares, and that rate hasn't
been tested); `power_samples` reads what the monitor daemon sampled
over one open session. A failed read is retried once, and a call takes at
most 18 s (D024).

#### Power over a window

The monitor daemon (`labctl monitor`, the `labctl-monitor` service) runs
a power poller: every board whose plug outlet meters is read about every
5 s (`power_sampling.sample_interval_seconds`), and the readings are kept
for 7 days (`retention_days`). To measure a workload:

1. `power_watch(sbc_name, minutes)`: the outlet is read about 3 times a
   second (`watch_hz`, the HS300's own refresh rate) until the watch
   ends. Call it a few seconds before the workload.
2. Note `server_time` from any labctl call just before the workload, and
   again just after it.
3. `power_samples(sbc_name, since=<first>, until=<second>)`.

The CLI and REST API give the same results: `labctl power samples` /
`GET /api/sbcs/<name>/power/samples`, `labctl power watch` / `POST
/api/sbcs/<name>/power/watch`. On the lab host, `labctl power measure
<sbc> -- <command>` runs all three steps around a command.

`energy_joules` is the energy over the covered part of the window, with
power taken as changing linearly between readings; `mean_watts` is that
energy over the covered time. Two readings no more than three baseline
intervals apart (15 s; the interval the poller reports in its heartbeat)
cover the time between them; the rest is listed
in `gaps`, longest first, and `coverage` is the covered share (1.0: no
gaps). Readings just outside the window carry its edges, so a window
between two readings is still covered. A window ending in the future is
cut at now (`until_clipped`). Asked right after `until`, the window's end
isn't covered yet when the next reading is still to come (up to 5 s
unwatched, a fraction of a second watched): the result then has
`readings_pending` and a `note` saying how long to wait before asking
again. `power_watch(minutes=0)` ends only the caller's own watches;
another caller's keep running (the result says until when).

`poller` says whether the poller is running (its heartbeat, every 5 s)
and how this board is being sampled (`state`: `sampling`, `not_metering`,
`error`, `missing_extra`; `rate_hz`, the readings a second the board can expect with the strip's budget shared; `watched`). With no poller and no
readings in the window the result is the `no_poller` error, not an empty
window; with readings but no poller it carries a `warning`. Other errors:
`sbc_not_found`, `no_power_plug`, `invalid_window` (unreadable times,
`until` not after `since`, `since` after now, or over 7 days),
`not_metering` (the poller found the outlet can't meter) and
`internal_error`.

The poller keeps one session open to each strip and reads one outlet per
query, at most `strip_queries_per_second` (4) a strip, all outlets
together; the HS300 serves about 6 a second to switching and reads
combined. A watched outlet goes ahead of the baseline, but a baseline
outlet overdue by a whole interval goes first, so watches can't starve
it; two watched outlets on one strip share the budget (about 2 Hz each).
The sysinfo (outlet ids, relay states) is re-read every 10 s, and at
once when an outlet starts or stops drawing (0.5 W): the reading that
crosses has `outlet_on` unknown, and otherwise it may lag a switch by up
to 10 s. Other
metering devices (Kasa SMART plugs) are read with a connection each
time, at most once a second. A lost session is reopened after 1 s, then
2, 4 … up to 60 s. Only one poller samples at a time: a second monitor
daemon's poller waits until the first one's heartbeat stops, and a
poller that finds its heartbeat taken over stops sampling. Pollers are told apart by a random id per process, not a pid (a container may share the host's name); after a crash the next poller starts once the old heartbeat is 30 s stale.

Like `power_read`, `power_samples` skips the hardware lock (D017) and is
neither claim-gated nor recorded. `power_watch` skips the lock too (it
writes a database row, no hardware, and is called just before a
workload), isn't claim-gated (it changes how often labctl reads the
outlet, not the board), and is recorded as `power_watch` /
`power_unwatch`; device custody doesn't count it as something done to
the board.

### Health Monitoring

| Tool | Parameters | Description |
|------|------------|-------------|
| `run_health_check` | `sbc_name` (optional) | Run health checks; omit name for all SBCs |

### SBC Management

| Tool | Parameters | Description |
|------|------------|-------------|
| `add_sbc` | `name`, `project`, `description`, `ssh_user` | Create a new SBC record |
| `remove_sbc` | `name` | Delete an SBC and all its assignments |
| `update_sbc` | `name`, `rename`, `project`, `description`, `ssh_user`, `status`, `custody_ack_required` | Edit SBC properties. `custody_ack_required` (a boolean, default off) makes a claim after a release that said `functional: no` need `acknowledge_nonfunctional` ([below](#custody)). It is a strict boolean: anything else (`"yes"`, `"on"`, `1`, `"1"`, the strings `"true"`/`"false"`) is refused by the SDK's argument validation before the tool runs (an error result, "Input should be a valid boolean"; nothing changed); `null` or the string `"null"` leaves it |

### Resource Assignment

| Tool | Parameters | Description |
|------|------------|-------------|
| `assign_serial_port` | `sbc_name`, `port_type`, `device`, `alias`, `baud_rate` | Assign serial port to SBC; the TCP port is auto-assigned (one above the highest in use, at least `serial.base_tcp_port`) |
| `remove_serial_port` | `sbc_name`, `port_type` | Remove serial port from SBC |
| `assign_power_plug` | `sbc_name`, `plug_type`, `address`, `index` | Assign smart plug to SBC |
| `remove_power_plug` | `sbc_name` | Remove power plug from SBC |
| `set_network_address` | `sbc_name`, `address_type`, `ip_address`, `mac`, `hostname` | Set network address for SBC |
| `remove_network_address` | `sbc_name`, `address_type` | Remove network address from SBC |

### Device Management

| Tool | Parameters | Description |
|------|------------|-------------|
| `add_serial_device` | `name`, `usb_path`, `vendor`, `model`, `serial_number` | Register a USB-serial adapter |
| `remove_serial_device` | `name` | Unregister a USB-serial adapter (refused while a board someone else has claimed has a port on it) |
| `serial_discover` | | Scan for connected USB-serial adapters |

### SDWire (SD Card Multiplexer)

| Tool | Parameters | Description |
|------|------------|-------------|
| `sdwire_to_dut` | `sbc_name` | Switch SD card to SBC (boot from SD) |
| `sdwire_to_host` | `sbc_name`, `force` (default false) | Switch SD card to host (for flashing). Proceeds only when the SBC's plug reports it off: refuses when it reports on, when the SBC has no plug, or when its state can't be read; `force=true` overrides (risks SD card corruption) |
| `sdwire_update` | `sbc_name`, `partition`, `copies`, `renames`, `deletes`, `reboot`, `no_plug_ok` | Copy, rename, or delete files on SD card partition (atomic: power off, mount, operate, unmount, back to DUT). Host `copies` sources must be allowlisted |
| `sdwire_ls` | `sbc_name`, `partition`, `path` (default `/`), `recursive` (default false), `max_entries` (default 1000) | List directory contents on an SD card partition using a read-only mount |
| `sdwire_cat` | `sbc_name`, `partition`, `path`, `max_bytes` (default 1 MiB, or `length` when larger; at most 3/4 of `mcp.max_read_mb` with `text`/`base64`, 1/2 with `hex`, and lowered to that), `encoding` (`text` default, `base64`, `hex`), `offset` (default 0), `length` (default: to the end) | Read a file, or a byte range of one, from an SD card partition with size and encoding guards; symlinks are not followed. See [Large files on the card](#large-files-on-the-card) |
| `sdwire_hash` | `sbc_name`, `partition`, `path`, `algorithm` (`sha256` default, `sha1`, `sha512`, `md5`, `crc32`), `offset` (default 0), `length` (default: to the end) | Hash a file, or a byte range of one, on an SD card partition, computed on the lab host: compare a file of any size without reading it |
| `sdwire_info` | `sbc_name` | Return partition-table and filesystem metadata for the SD card |
| `sdwire_add` | `name`, `serial_number`, `device_type` | Register an SDWire device |
| `sdwire_remove` | `name` | Unregister an SDWire device |
| `sdwire_assign` | `sbc_name`, `device_name` | Assign SDWire device to SBC |
| `sdwire_unassign` | `sbc_name` | Remove SDWire assignment from SBC |
| `sdwire_discover` | | Scan for connected SDWire devices |
| `flash_image` | `sbc_name`, `image_path`, `reboot`, `post_flash_copies`, `no_plug_ok`, `timeout`, `stall_timeout` | Flash raw disk image (.img/.img.xz/.img.gz) to SD card with safety checks. Host paths must be allowlisted (see [Host file access](#host-file-access-allowlist)). Stops after `timeout` seconds (default: 600 plus 1 s per MiB of image, 8 s per MiB of a .xz/.gz file, and at least 1800) or when the card takes no data for `stall_timeout` seconds (default 90); see [Stopped writes](#stopped-card-writes) |

`sdwire_update` and `flash_image` power the SBC off first (if it can't
be switched off they refuse and write nothing; a board with no power plug
is refused unless `no_plug_ok=true`, once you've made sure it is off) and
**leave it off** unless `reboot=true`. Their confirmation plan says
whether the board is switched off (`will_do.power_off`):
`sdwire_update` then power-cycles it (waiting the outlet's minimum, as
for `power_cycle`), `flash_image` powers it
on. With `reboot=true` the `pre_power` relays are checked before anything
is switched. Both keep the caller's claim alive while they write, and
with `reboot=true` leave the board off if the claim was lost meanwhile
or someone else has claimed the board or a board sharing its hardware
(see [Claims](#claims-exclusive-access-coordination)).

### Stopped card writes

A `flash_image` that times out, stalls, or fails is **stopped** (#71,
D022): labctl kills the decompressor, closes `dd`'s input and has `sudo`
relay SIGTERM to `dd`, then waits for them to exit. The error says
which of three things happened:

| Error starts with | Meaning |
|---|---|
| `Error: Flash timed out after Ns, and was stopped: dd has exited after N bytes; the card is incomplete. SD card left on host for inspection.` | The overall bound (`timeout`) passed; the writer has exited |
| `Error: Flash stalled (no progress for Ns), and was stopped: ...` (`; no data from xz` when the decompressor produced nothing) | The card took no data for `stall_timeout` seconds (a failing card); the writer has exited |
| `Error: Flash ...; dd was told to stop but could not be confirmed stopped (after 60s): the card may still be being written; don't switch or pull it. The SD card stays on the host; your claim on '<sbc>' is renewed until the write has ended.` | `dd` is stuck in a write (it can only die when the write returns). Don't switch or pull the card. Your claim keeps being renewed after the call returns, until `dd` exits; with no claim, the text says nothing reserves the board |

While a writer may still be running, `flash_image`, `sdwire_update`,
`boot_test`'s deploy, the reads (`sdwire_ls`/`cat`/`hash`/`info`) and SD
card switches on that card are refused with `... is still running: the
card may still be being written; don't switch or pull it` (also `dd is
still writing /dev/sdX (pid N)` for a `dd` left by another process).
The `umount` and `sync` after file updates (`sdwire_update`,
`post_flash_copies`, `boot_test`'s deploy) each give up after 120 s plus
1 s per MiB copied, and report in the same way, with the claim kept until they end. A refused
`sudo` (no NOPASSWD rule) says `nothing was written to the card`.

`sdwire_ls`, `sdwire_cat`, `sdwire_hash` and `sdwire_info` don't change the card or the
board's power. A card already on the host is read in place and left there.
A card on the DUT is switched to the host and back only when the SBC is
known to be off; otherwise they refuse with `"error": "powered_on"` or
`"power_unknown"` (no power plug, or its state can't be read) and switch
nothing. Once you've made sure such a board is off, `sdwire_to_host(force=true)`
moves the card to the host, and the read tools then read it in place.
Which side the card is on can't be read back from the SDWire: it is
inferred from whether the reader sees media (probed again 1 s later when
it finds none; if the probe can't tell, the kernel's cached size, which
can lag), so a switch made at that moment by another process can be
misjudged. Hold the
board's claim while you work (see [Known limits](#security-considerations)).
They return JSON; errors carry `error` and `message`
(e.g. `path_not_found`, `size_limit_exceeded`, `binary_content`: retry with
`encoding="base64"`).

#### Large files on the card

One `sdwire_cat` call reads at most `max_bytes`, and the content it
returns can't go past `mcp.max_read_mb` (4 MiB by default): a tool
result of several MiB has dropped Claude Code's MCP connection, which
then had to be reconnected by hand with `/mcp` (#78). The limit counts
the content as returned, so `max_bytes` goes up to 3/4 of it with
`text` or `base64` (3 MiB by default; text keeps that margin for JSON
escapes) and half with `hex` (2 MiB). A larger
`max_bytes` is lowered to that, so a generous one still reads a file
that fits; a file or `length` that doesn't is refused with
`size_limit_exceeded`, with the most allowed in `max_read_bytes`. Left
out, `max_bytes` is 1 MiB, or `length` when that is larger, and never
over that limit. Text that still escapes past the limit as sent is
refused with `result_too_large`: retry with `base64`. The result is
escaped twice on the way (in its own JSON, then again inside the
JSON-RPC message), so a newline or tab costs 3 bytes, a quote 4 and a
non-ASCII or control character up to 7; text dense in those can be
refused below `max_bytes`. An I/O error from the card reader is `read_failed`.
If unmounting the partition after a read (`sdwire_ls`, `sdwire_cat`,
`sdwire_hash`) doesn't finish in 120 s and is stopped, the result is
`card_left_on_host`: the card stays on the host, since the partition may
still be mounted there (#71). Check it, then `sdwire_to_dut`. If the
umount couldn't even be confirmed stopped, your claim is renewed until it
ends, as for a flash.

`sdwire_cat` is registered without structured output, so its result
goes out once, as text, and the limit is what goes on the wire (other
tools also repeat their result as structured content). The 8 MiB read
that dropped the connection went out at over 20 MB, as text and again
as structured content.

- To read a larger file, read it in parts: `offset` and `length` (at most
  `max_bytes`, which follows `length` when left out). The result's `size` is the whole file's, `bytes_read` is
  how much came back (less than `length` at the end of the file), and
  `truncated` is true while there is more after it. Read a text file in
  parts with `encoding="base64"`: a part that starts or ends inside a
  UTF-8 character fails as `binary_content` (the refusals that suggest
  parts say so for text).
- To check that a file didn't change, hash it instead of reading it:
  `sdwire_hash` reads the file on the lab host in chunks, so any size
  works, and returns `digest` (lowercase hex; `crc32` as 8 digits),
  `bytes_hashed`, and `changed`: true when the file's size or mtime
  moved while it was hashed (hash it again; the metadata is the file's
  after hashing). It takes the same `offset` and `length`, handles the
  card exactly as the other read tools do, and keeps the caller's claim
  alive from the switch to the host until the card is back (as
  `sdwire_cat` does). Like every tool it runs under the server's
  hardware lock, so other tool calls wait while it hashes: a multi-GB
  file through a slow reader takes minutes, so hash a range when that
  matters. md5 and sha1 are computed as non-security hashes,
  so they work on FIPS-mode hosts whose Python allows that; where it
  doesn't, the error is `algorithm_unavailable`.

```yaml
mcp:
  # max_read_mb: 4    # per sdwire_cat call
```

### Images

| Tool | Parameters | Description |
|------|------------|-------------|
| `list_images` | | The images in `mcp.upload_dir` (`images`: `name`, `path`, `size`, `modified`, and `uploaded_by` and `sha256`, null for a file put there or changed another way), `max_upload_mb`, and in `upload` how to upload one (over stdio: the alternatives). An error when uploads are off |
| `delete_image` | `name` (the bare name `list_images` shows) | Delete an image from `mcp.upload_dir`: only its uploader or an operator may, and only an operator when it has no known uploader. A tool already reading it goes on reading it |

See [Uploading images](#uploading-images).

### Serial I/O

| Tool | Parameters | Description |
|------|------------|-------------|
| `serial_capture` | `port_name`, `timeout`, `until_pattern`, `tail` | Capture serial output until timeout or pattern match. A long capture keeps the caller's claim on the board alive ([below](#claims-exclusive-access-coordination)) |
| `serial_capture_start` | `port_name`, `path`, `append`, `max_minutes` | Capture a console straight to a file in the background, across power cycles, and return a `capture_id` ([below](#capturing-to-a-file)) |
| `serial_capture_stop` | `capture_id` | End that capture: path, bytes, start and end time, why it ended, gaps |
| `serial_capture_status` | `capture_id` | The same for a running capture, or for all of yours |
| `serial_send` | `port_name`, `data`, `newline`, `capture_timeout`, `capture_until`, `keys`, `data_hex` | Send data to serial port, optionally capture response. Control characters can't travel in `data` (clients drop them), so name keys in `keys` (`["F11"]`, `["Down", "Enter"]`, `["Ctrl-C"]`; xterm encodings, not yet checked on real firmware; a short pause between keys; function keys differ by terminal type, so firmware that ignores one needs its own sequence as `data_hex`) or give raw bytes as `data_hex`; `newline` defaults to off with either. The confirmation shows the exact bytes (`will_do.bytes_hex`). `capture_until` applies only with `capture_timeout` |
| `serial_expect_send` | `port_name`, `expect`, `data`, `newline`, `within_ms`, `expect_timeout`, `capture_timeout`, `capture_until`, `keys`, `data_hex` | Wait for a pattern on the console, then send at once ([below](#sending-on-a-prompt)) |

Both stop at the first match of their pattern (`until_pattern`,
`capture_until`), which the result's first line names (`[Captured 12
lines in 3.4s, pattern 'login:' matched]`, or `timeout`). A match can
come in the middle of a line that is still being printed: the capture
then goes on to the end of the line, for at most 0.3 s (so a prompt,
which has no newline, returns promptly) and never past the timeout. The
time in the first line is the time to the match. With `tail`, the matched
line is always in the output, also when that takes more than `tail` lines
(others can arrive together with it).

#### Sending on a prompt

Some prompts take input only for a moment: a Jetson's UEFI accepts F11 for
5 s after `F11   to enter Boot Manager Menu.`, too short for an agent to
read the prompt and then call `serial_send`. `serial_expect_send` does both
in the server (#83, D032):

```
serial_expect_send(port_name="jetson-nano-2", expect="F11 +to enter Boot Manager",
                   keys=["F11", "F11", "F11"], within_ms=500, expect_timeout=90,
                   capture_timeout=8, capture_until="UEFI SD Device")
```

- **`expect`** is a regex matched per line, as `until_pattern`, and also on
  a line that hasn't ended yet. Only output from the start of the wait on
  counts.
- **`data`, `newline`, `keys`, `data_hex`** are as in `serial_send`, except
  that a call that gives none of them is refused instead of sending Enter.
- **`within_ms`** (default 500) is the deadline from the arrival of the
  match to the first byte. If it has passed, the data is **sent all the
  same** and `deadline_met` is false: a retry couldn't be any sooner.
- **`expect_timeout`** (default 90 s, at most 3600): without a match by then,
  nothing is sent.
- **`capture_timeout`, `capture_until`** capture the response. Only output
  received after the send can match `capture_until`. The capture ends early,
  with `capture.ended_early` saying why, when the claim is lost or the port
  is reassigned, and when the call is cancelled.
- **With a power cycle:** the wait holds the console but not the server's
  hardware lock, so other tools run meanwhile, `power_cycle` on the same
  board included. Get the confirm tokens of both calls first, then send
  both confirming calls in one message, this one first. If the prompt
  comes well after power-on, calling it right after the power cycle works
  too. The wait goes on if the console drops with the board's power.
- **One confirmation** covers the wait and the send; `will_do` shows the
  bytes.

It returns JSON:

```json
{"sent": true, "bytes_sent": 15,
 "matched_line": "F11   to enter Boot Manager Menu.",
 "waited_seconds": 18.2, "send_delay_ms": 6.4, "within_ms": 500.0,
 "deadline_met": true, "console_gaps": 0,
 "capture": {"output": "…", "lines": 12, "pattern_matched": true,
             "elapsed_seconds": 2.1}}
```

`output_before_send` is added when more came after the matched line before
the first byte went out. When nothing was sent, `sent` is false, `message`
explains, and `error` is one of:

| `error` | Meaning |
|---------|---------|
| `expect_timeout` | No match in time. `last_output` has the last 20 lines (empty if the console connection was lost and the port couldn't be checked since) |
| `claim_lost` | Your claim was released or expired during the wait |
| `sbc_claimed`, `claim_required`, `board_busy` | As for any call on the board, before the wait or right before the send |
| `claim_unchecked` | The claim or the port's assignment couldn't be read right before the send |
| `cancelled` | The client cancelled the call or hung up, or the server is exiting |
| `stopped` | The port was removed or reassigned during the wait |
| `console_unavailable` | Another program has the port, it wasn't connected, or the connection was lost between the match and the send |
| `send_failed` | The console went away during the write: some of the data may have gone out. `sent` is null |
| `unknown_port`, `no_tcp_port`, `bad_arguments` | Nothing was tried |

The send is recorded in the activity stream as `serial_send`; a wait that
sent nothing isn't recorded.

#### Capturing to a file

`serial_capture_start(port_name, path)` returns at once, and every byte
the console prints goes to `path` as it arrives until
`serial_capture_stop(capture_id)`. Use it for output too long for a tool
result, or to have everything around a power cycle: the connection stays
open while the board is off, so nothing is lost at the boundary.

- **The file** must be inside `mcp.allowed_write_paths`
  ([Host file access](#host-file-access-allowlist)). It holds the raw bytes
  received. An existing file is refused unless `append=true`; missing
  directories are created.
- **Other calls keep working on the port.** One reader in the server owns
  the ser2net connection and shares it, so `serial_capture`, `serial_send`
  and `boot_test` can be used during the capture. Other processes (the
  CLI, another agent's stdio server) can't open the port until it ends:
  ser2net allows one connection per port.
- **Gaps.** If the connection drops (a USB adapter powered by the board, a
  ser2net restart), the capture connects again and lists the outage in
  `gaps`: `lost_at`, `back_at` (null if it never came back), and `at_byte`, the place in this capture's
  output. What the board printed meanwhile isn't in the file. The first 100
  are listed; `gap_count` has them all.
- **It ends** at `serial_capture_stop`; after `max_minutes` (default 120,
  at most `claims.max_duration_minutes`); when your claim is lost or you
  release the board (`release_sbc` then lists it in `captures_ended`); when
  someone else claims the board or one sharing its hardware; when the
  port is removed or reassigned; on a write
  error; with less than 1 GiB of disk free; and when the server exits.
  `end_reason` says which. A claim you hold, or take later, is kept alive while it runs.
- Captures are known to the server that runs them, and forgotten when it
  restarts; their files stay.

### Boot Testing

| Tool | Parameters | Description |
|------|------------|-------------|
| `boot_test` | `sbc_name`, `expect_pattern`, `runs`, `timeout`, `image`, `dest`, `partition`, `output_dir`, `stop_on_failure`, `background` | Automated boot reliability testing with deploy and serial capture. `image` is an uploaded image's name or a path in `allowed_read_paths`; `output_dir` must be in `allowed_write_paths`. Keeps the caller's claim alive while it runs and stops between runs once the claim is lost or someone else claims the board ([below](#claims-exclusive-access-coordination)) |
| `boot_test_status` | `test_id`, `after_run`, `wait_seconds` | A test's state and runs as JSON, or all of yours; can wait for the next run |
| `boot_test_stop` | `test_id` | End a test before its next power cycle |

**Reading the result.** It is text: a line per run (`PASS`/`FAIL`, the
time to the pattern, why it failed) and a `Result:` line with the pass
rate. If it starts with `Stopped: <reason>`, the test ended before all
its runs, and the `Result:` line says `INCOMPLETE, ... in N of M runs`,
or `STOPPED before the first run`: report it as incomplete, not as a pass
rate. [Claims](#claims-exclusive-access-coordination) has the reasons it
stops. If you hold the claim and another agent has asked for the board
(`request_sbc_release`), the text ends with `[claim advisory] Pending
release request(s)`. Your claim's status comes beside the text
([Result shapes](#result-shapes)).

**Stop at a failure.** With `stop_on_failure=true` a run that fails ends
the test: no further run starts and the board's power isn't touched again.
Use it when a failed boot can fall back to another OS (Linux on the SD
card, say), which the next run's power cycle would cut off without a
shutdown. The result then has a line `stopped_early: true` (the `Result:`
line says `INCOMPLETE`), or `stopped_early: false` if the failed run was
the last one, and says how many runs were attempted, how the board was left
and what the failed run printed last (at most 40 lines, each marked `  | `,
without terminal control sequences). If the power cycle itself failed, it says so: the board
may then be off. A `WARNING:` line says when your claim turned out to be
lost: the failure may then be someone else's doing. `Stopped:` at the start
still means only the claim reasons above.

**Output files.** With `output_dir`, each run made writes one file,
`run_01.txt`, `run_02.txt`, ..., replacing one of that name. It holds the
run's console output. A run with none (nothing, or only blank lines) gets
a note instead, starting `[labctl boot_test: NO CONSOLE OUTPUT CAPTURED in
run N of M]`, that says whether the run timed out or how else it ended. The
file is written as the output arrives, so it can be followed during the
run. If the console connection is lost during a run, the test connects
again, and the run's line says `console connection lost N time(s)`: output
may be missing. Files that couldn't be written are listed at the end of the result
(`WARNING: ... NOT saved`).

**What counts as a run's output.** The console is opened before the
power-off, and the pattern is looked for in everything from the end of the
off-time on. Output from before, such as the old system's prompt, can't
pass a run. The time to the pattern counts from 1 s after power-on; a
pattern that came earlier shows as 0.0 s.

`results.jsonl` in the same directory gets one JSON line per run (test ID,
run, passed, seconds, start and end time, last line, error) and is added
to, not replaced, by later tests.

**Many runs: `background=true`.** The call makes the same checks (and
needs the same confirmation), then returns a `test_id` at once. Follow the
test with

```
boot_test_status(test_id, after_run=<runs_attempted so far>, wait_seconds=60)
```

which returns when the next run has ended, or after 60 s, until `status`
is no longer `running`:

| `status` | Meaning |
|---|---|
| `running` | Runs are being made |
| `finished` | Every run was made, or `stop_on_failure` ended it (`stopped_early`) |
| `stopped` | It ended before all its runs: `stopped_reason` (the claim was lost, another program took the console, or `boot_test_stop`) |
| `failed` | An error outside the runs, such as the deploy: `error` |

Once it is over, `summary` is the text a waiting `boot_test` returns.
`boot_test_stop(test_id)` ends a test before its next power cycle; the run
in progress goes on to its end (during the deploy, the first run is still
made, since it switches the board on again). A test ends with its server:
over stdio that is when the session ends, over HTTP when the service is
stopped or restarted. The server first lets a deploy or power cycle in
progress switch the board back on. It can't when it is killed (SIGKILL,
which systemd sends 10 min after asking it to stop; calls that have no
board switched off get 80 s). Tests are
forgotten when the server restarts; `results.jsonl` stays.

Without `background` the call returns when all runs are done. Each run
takes the cycle delay (as for `power_cycle`: 3 s unless another is
stored), about a second, and up to `timeout`, so the default 10 runs of
30 s can take 6 minutes, plus the deploy. It reports its runs as
[progress](#idle-timeouts), which keeps the client from dropping it as
idle. `boot_test_status()` without a `test_id` lists such a test too, for
example after the client gave up on the call.

**What else can run meanwhile.** While a test runs, calls of the same
server that would operate or reconfigure its board, or a board sharing its
hardware (outlet, SDWire, console, relay channel), are refused at once with `"error": "board_busy"` and
the `test_id`; so is `release_sbc` of its board. `serial_capture_start` is
allowed. Calls for other boards go on: the test holds the server's
hardware lock only for its deploy and each power cycle, not while the
board boots. Other processes are kept off the board by your claim.

### Actuators and Bindings

Actuators are USB relay boards; a binding wires one relay channel to an
SBC for a named purpose (`recovery_mode`, `power_button`, ...). Agents
normally use the binding verbs.

| Tool | Parameters | Description |
|------|------------|-------------|
| `actuator_list` | | List provisioned actuators |
| `actuator_probe` | `name` | Check that an actuator is reachable (records the result on the actuator) |
| `actuator_add` | `name`, `driver` (`lcus1_serial`), `device_path`, `vid`, `pid`, `serial_no`, `channels` (default 1) | Register an actuator. **Privileged**; `device_path` must be under `/dev/lab/`, `/dev/serial/by-id/`, `/dev/ttyUSB*` or `/dev/ttyACM*` |
| `actuator_remove` | `name` | Remove an actuator and the bindings on its channels. **Privileged** |
| `actuator_set` | `name`, `channel` (1-based), `state` (`open`/`closed`) | Drive a channel directly, bypassing bindings (wiring checks only). **Privileged** |
| `bind` | `sbc_name`, `purpose`, `actuator`, `channel`, `mode` (`latch`/`momentary`), `active_when` (`closed` default, or `open`), `pulse_ms` (required for `momentary`), `sample_phase` (`none` default, or `pre_power`; `post_power` is refused by labctl (`ResourceManager`), not implemented yet), `notes` | Bind an actuator channel to (SBC, purpose). `pre_power` bindings are set to their desired state whenever labctl powers the board on |
| `unbind` | `sbc_name`, `purpose` | Remove a binding |
| `bindings_list` | `sbc_name` (optional) | List bindings, for one SBC or all |
| `actuate` | `sbc_name`, `purpose` | Drive a latch binding to its active state (desired = asserted) |
| `release` | `sbc_name`, `purpose` | Drive a latch binding away from active (desired = released) |
| `press` | `sbc_name`, `purpose` | Pulse a momentary binding for its `pulse_ms` |
| `actuation_status` | `sbc_name`, `purpose` | Desired vs. last state of a binding, with its actuator and channel |

The privileged tools refuse unless `mcp.allow_admin_actuator_ops: true` is
set in the config (default off).

### Recovery

| Tool | Parameters | Description |
|------|------------|-------------|
| `enter_recovery` | `sbc_name` | Probe the `recovery_mode` actuator, then power off, wait, assert the strap, power on. Aborts before any power change if the actuator is unreachable |
| `exit_recovery` | `sbc_name` | The same sequence, releasing the strap (normal boot) |

Both need a `recovery_mode` binding and a power plug on the SBC. The wait
is the same minimum as `power_cycle`'s: the largest stored power-cycle
delay among the boards on the SBC's plug outlet, each counting as 3.0 s if
it has none. The result names the board it came from.

### Claims (Exclusive Access Coordination)

| Tool | Parameters | Description |
|------|------------|-------------|
| `claim_sbc` | `sbc_name`, `duration_minutes` (default `claims.default_duration_minutes`), `reason` (optional), `agent_name`, `context`, `hold` (`fixed` or `session`, default `fixed`), `custody_id` (optional), `idle_timeout_minutes` (with `hold="session"`; [below](#session-claims)) | Claim exclusive access to an SBC. The duration must lie within `claims.min_duration_minutes`..`max_duration_minutes`. With `hold="session"` the claim lasts as long as the MCP session instead ([below](#session-claims)); `duration_minutes` is then not used (the result says so in `note`). Claiming a board you already hold switches its hold. `agent_name` is remembered for later calls over stdio, and per user with authenticated HTTP; an unauthenticated HTTP server uses it for that call only (its clients can't be told apart). Without one the claim is named after the remembered or authenticated name, else `unnamed-...`, which `claims.require_agent_name` refuses (`agent_name_required`). Also `custody_id` (optional): the result's `custody` reports what happened to the board since your last release ([below](#custody)), and `acknowledge_nonfunctional` (default false), needed on a board with `custody_ack_required` whose last release said `functional: no` ([below](#custody)). It is a strict boolean: anything else (`"yes"`, `"on"`, `1`, `"1"`, the strings `"true"`/`"false"`, `null`) is refused by the SDK's argument validation before the tool runs (an error result, "Input should be a valid boolean"; nothing claimed or recorded) |
| `release_sbc` | `sbc_name`, `summary`, `functional_state`, `functional` (`yes`/`no`/`unknown`), `fingerprint` (all optional) | Release your claim (this session, or your user over authenticated HTTP), with a release statement for the next holder ([below](#custody)). The result adds `statement` and `observed` |
| `record_change` | `sbc_name`, `category` (`software`, `boot`, `storage`, `firmware`, `config`, `hardware`, `other`), `description` (at most 1024 bytes as UTF-8), `revert_hint` (optional, at most 1024 bytes; blank means none) | Declare a change you made to a board you hold, for its later holders ([below](#custody)). Needs your own active claim on the board: this session, or your user from any session over authenticated HTTP (D013); a `custody_id` grants nothing and there is no operator override. Append-only, at most 100 per claim. The result is `{"status": "recorded", "sbc_name", "change"}`. The three texts are strings, recorded as given (text that looks like JSON included); a missing, null or non-string `category` or `description`, or a null or non-string `revert_hint` (leave it out or send `""` for none), is refused by the MCP SDK's argument validation, not with a labctl code. Refused, with nothing recorded: `invalid_category` (a category string not in the list; with `valid_categories`), `invalid_change` (blank or over-long text, or a lone surrogate; with `field`), `unknown_sbc`, `claim_not_found`, `not_claimant`, `too_many_changes` |
| `renew_sbc_claim` | `sbc_name`, `duration_minutes` | Extend an active claim's deadline. A session claim is only heartbeated: `duration_minutes` is not applied (the result's `note` says so) |
| `list_claims` | — | List all active claims across the lab |
| `get_claim` | `sbc_name` | Get the current claim on an SBC. When your own claim on it lapsed, the result's claim notices say how ([below](#claim-status-and-warnings-in-results)) |
| `get_custody` | `sbc_name`, `custody_id` (default: yours), `since` (ISO-8601) | The full custody record of an SBC ([below](#custody)) |
| `request_sbc_release` | `sbc_name`, `reason` | Politely ask the claimant to release |
| `force_release_sbc` | `sbc_name`, `reason` | Operator override — forcibly release (operators only, D013) |

**Claim enforcement:** every tool that changes a board checks its claim:
operating it (`power_on/off/cycle`, `serial_send`, `serial_expect_send`, `serial_capture` and
`serial_capture_start` (it holds the console's connection), `sdwire_to_host/dut`,
`sdwire_update`, `sdwire_ls/cat/hash/info`, `flash_image`, `boot_test`,
`actuate`/`release`/`press`, `enter_recovery`/`exit_recovery`) and changing
its configuration (`update_sbc`, `remove_sbc`, `assign_serial_port`,
`assign_power_plug`, `set_network_address`, the matching `remove_*` tools,
`sdwire_assign`/`unassign`, `bind`/`unbind`), plus `actuator_set` and
`actuator_remove` on channels bound to a claimed board, and
`remove_serial_device` of an adapter a claimed board has a port on (by
its link, its registration, or a path resolving to the same device). A claim also
covers the board's hardware: if two boards share a plug outlet, SDWire,
serial device or relay channel, a claim on either refuses other users'
tools that operate the other (the error names the claimed board), and
`claim_sbc` refuses a board whose shared hardware someone else holds.
Configuration tools only change the named board's records, so they check
that board alone; assigning hardware another board already uses checks
that board's claim. Boards match by plug type, address text and outlet
(a row saved with outlet 0 matches every outlet on its address), by
SDWire, by serial device path (symlinks resolved), registered adapter
or ser2net TCP port (a TCP port another board's port uses is refused),
and by relay device path (symlinks resolved) or USB serial number and
channel. Two different addresses for one plug (a hostname and its IP)
are not recognised as the same, nor are relay records known only by
VID/PID. Give a single-outlet Kasa plug outlet 1: it ignores the outlet
number, so another number would switch the same plug without matching.
`actuator_set` drives raw relay channels, so leave
`mcp.allow_admin_actuator_ops` off when agents share the lab. If someone else
holds the claim, a structured JSON error is returned with
`"error": "sbc_claimed"` and hints. The claimant's calls proceed and
heartbeat the claim. A claim stops protecting the board when it expires;
for `claims.grace_period_seconds` after that, only its holder can claim
the board again (but someone may claim a board that shares its hardware
meanwhile, which then blocks the re-claim). Claiming a board you already hold (e.g. from an
earlier session) returns `"status": "already_claimed"` and renews it for
the requested duration (without re-checking boards it shares hardware
with).

**Long calls keep the caller's claim alive** (issue #2). A claim's
deadline otherwise moves only when a call starts, so one long call could
outlast it. While `boot_test`, `serial_capture`, `serial_expect_send`, `sdwire_update`,
`flash_image` or a capture to a file run, a claim the caller already holds on the board is
heartbeated in the background (every quarter of the claim's current
duration, between 5 and 60 s). Nothing is claimed for a caller who holds no claim.
Between steps they check again and stop rather than act on a board the
caller no longer holds:

- `serial_expect_send` checks every 5 s while it waits, and right before
  it sends.
- `boot_test` checks before each run's power cycle. It stops when
  someone else has claimed the board or a board sharing its hardware,
  when the caller's claim was lost meanwhile (released, force-released
  or expired), or (with `claims.require_claim`) when nobody holds it.
  The result then starts with `Stopped: <reason>`, says
  `STOPPED after N of M runs`, and its result line is
  `Result: INCOMPLETE, ...` (or `Result: STOPPED before the first run`,
  with the board left off if the deploy had powered it off).
- `sdwire_update` and `flash_image` with `reboot=true` check the same
  before the reboot. If the check fails, the card is written but the
  board is **left off**, and the result says why: `Not power cycled:
  <reason>` (`Not powered on:` for `flash_image`) when the caller's own
  claim was lost, or `<board> is left off (not power cycled) because
  '<other board>' is now claimed by '<agent>'` when someone else claimed
  it or a board sharing its hardware.

These checks follow the claim the call started with: if it was released
and the same user claimed the board again (say from another session),
the call still stops. A database error during them counts as a missed
heartbeat; only when the claim's deadline passes without a successful
one does it count as lost. A caller holding no claim has no deadline,
so its call stops once the checks have failed for 60 s in a row
(`claims on '<sbc>' couldn't be checked for 60 s`). If the claim can't
be read when the call starts, the call goes on without keeping it alive
(logged).

A fixed claim still has to cover the gaps between calls: size it for the
whole workflow and `renew_sbc_claim` between long steps, or claim with
`hold="session"`.

#### Session claims

A fixed claim lasts `duration_minutes` from the holder's last call on the
board, and a lapse passes silently while the agent works off the board's
tools (SSH, building or analysing on the host): on SLM-OS #475 a
120-minute claim expired and an hour of work then ran on the unclaimed
board (#73). `claim_sbc(..., hold="session")` keeps the claim for as
long as the MCP session lasts, however far apart its calls are:

- **stdio**: the server heartbeats the session's claims every 30 s while
  it serves its client. When the server exits (the client goes away,
  closing its stdin, or it returns normally), it ends them as
  `session-lost`: the holder made no release statement, so the next
  claimant's custody says the board's state is unknown
  ([below](#custody)). A new stdio session is a new identity: it gets no
  lapse warning about them. A SIGINT alone doesn't stop the server
  while its stdin is open. If the server dies without ending them
  (SIGTERM, killed, or crashed), they expire
  `claims.session_timeout_minutes` after its last heartbeat, like any claim whose session is gone: a process that looks
  gone may only be in another PID namespace (a container sharing the
  database), so the dead-session sweep doesn't release it sooner. The
  server also stops heartbeating once its parent process (the client)
  is gone.
- **HTTP** (API keys required; an unauthenticated server refuses with
  `session_hold_unavailable`, since its clients can't be told apart):
  every tool call by the claim's user, of any kind (`get_claim`,
  `list_claims` included), heartbeats it. It expires
  `claims.session_timeout_minutes` (default 30) after the user's last
  call. A server restart doesn't end it: stopped with SIGTERM (systemd,
  `update.sh`), the server leaves its claims open, and they stay the
  user's (the user's next session holds them, as the same owner), or
  expire after the heartbeat window if the user doesn't come back. An
  interactive stop (SIGINT, Ctrl-C) or a normal exit ends the claims of
  this server process as `session-lost` (as above); the same user's next
  session is then told the claim lapsed.

  Without authentication (fixed claims only) a SIGTERM restart leaves a
  claim with no owner: on the restarted server it is nobody's, so it
  refuses its own agent with `sbc_claimed` until it expires. Free it
  with `force_release_sbc` (an unauthenticated caller is an operator),
  or wait for it to expire.

A session claim's `duration_seconds` is that heartbeat window, so
`lab://claims`, `labctl claims list`, the dashboard and the SBC page show
it as held for its session rather than counting down. Release it with
`release_sbc` when done, as any claim.

**Idle timeout of one claim.** `claim_sbc(..., hold="session",
idle_timeout_minutes=N)` sets how long this claim outlasts the last sign of
life, instead of `claims.session_timeout_minutes`. It must lie within
`claims.min_duration_minutes`..`max_duration_minutes` (24 h unless
configured), else `idle_timeout_out_of_bounds`. Over HTTP use it when you
will be off labctl's tools for longer than the default; over stdio a live
session's claim never idles out, so it only sets how long the claim
outlasts a server that was killed. Claiming the board again with
`hold="session"` keeps a timeout longer than the lab's default (within
the current maximum) unless you give another. A fixed claim's idle
timeout is its `duration_minutes` (`idle_timeout_needs_session`).

#### Idle timeouts

Everything that ends something for being idle, and how to tell which one
it was (#134):

| Timeout | Default | What it covers | When it fires | Set by |
|---|---|---|---|---|
| Client's idle limit on a tool call (Claude Code) | 30 min stdio, 5 min HTTP | One call that sends neither a result nor progress | The **client** reports `sent no response or progress for Ns; aborting` and drops the call. labctl works on: a `boot_test` finishes its runs and writes its `output_dir` | Client: `CLAUDE_CODE_MCP_TOOL_IDLE_TIMEOUT` (ms), or `timeout` (ms) for the server in the MCP settings |
| Client's move to the background (Claude Code) | 2 min | One call | Nothing is lost: the result comes later | Client: `CLAUDE_CODE_MCP_AUTO_BACKGROUND_MS` |
| Fixed claim | 30 min | Time since the holder's last call on the board, or renewal | The claim lapses: `expired at ... (claim idle timeout: N min without a call on the board)` | `duration_minutes`; `claims.default_duration_minutes` |
| Session claim, stdio | none while the session lasts | After a killed server: time since its last heartbeat | The claim lapses: `... without a sign of life from its session` | `idle_timeout_minutes`; `claims.session_timeout_minutes` |
| Session claim, HTTP | 30 min | Time since the user's last tool call | As above | As above |
| HTTP session | 24 h | A connection without a request | Its session ID answers 404 and the client connects again. Its claims stay the user's | `mcp.http_session_idle_minutes` |
| Confirm token | 2 min | A destructive call's plan | `confirmation_failed`: ask for a new plan | fixed |

**Progress.** So that a long call isn't dropped, every tool call sends an
MCP progress notification each 15 s when the client asked for progress
(Claude Code does), also while it waits for another call to finish:
`boot_test: 4 of 15 runs done, the last one PASS (131.0 s) (610 s)`. A
per-server `timeout` in Claude Code still ends a call that takes longer in
all, whatever it reports.

To keep a claim without touching the board, call `renew_sbc_claim`.

#### Claim status and warnings in results

Tool results report the caller's claims, so a claim that runs out
mid-task doesn't go unnoticed. When there is something to report, the
result has a **second content block**: a JSON object with these keys.
The first block (and the structured `result`) is the tool's own output,
unchanged, so JSON stays parseable and a console capture or a file read
off the card is never mixed with it. Clients that read only the
structured result find the same object there as `claim_notices`.
`sdwire_cat` has no structured result (so a large read isn't sent
twice): its notices are only in the second block.

- `claim_status`, for each board the call was about where the caller
  holds the claim or held the latest one: `held`, `hold`,
  `claim_expires_in` (seconds) and `expires_at`, or `lapsed: true` with
  the claim and a `warning`.
- `claim_warnings`: a fixed claim of the caller's, on any board, with
  less than 10 minutes left (or less than half its duration, if that is
  shorter); and a claim of the caller's that lapsed (expired,
  force-released, or its session ended) in the last 24 hours with nobody
  having claimed the board since. A lapse is reported on every call about
  that board until it is claimed again, and once (per server process) in
  calls about other boards.

Nothing is added for a caller who never claimed, for a claim the caller
released, or while `claims.enabled` is off. (Calling a tool function
directly from Python returns its own result only.) A call on the board renews
the caller's fixed claim (as above), so its own result never warns about
that claim's expiry.

The same block carries `server_outdated` when labctl was updated under the
server; see [After an update](#after-an-update).

With `claims.require_claim: true` (default `false`), the tools that name
a board (all of the above except `actuator_set`/`actuator_remove`) also
refuse on a board nobody has claimed, with `"error": "claim_required"`:
agents must `claim_sbc` first. Only the board named in the call needs the
caller's claim; boards it shares hardware with just must not be claimed
by someone else. A value that isn't a boolean counts as `true` (with a
warning) unless it plainly means off (`"false"`, `"no"`, `"off"`, `0`). Other read-only tools are never refused.
When the caller's own claim on the board has lapsed (in the last 24
hours, as for the notices above), the refusal names
it (`your claim on '<sbc>' (claimed by '<agent>' at <time>) expired at
<time> (claim idle timeout: ...)`, or was force-released, or its session ended) and carries it as
`lapsed_claim`. This is the strict mode #73 asked for: a lapse ends in a
refusal instead of a call on an unprotected board.

#### Custody

Custody says what labctl recorded about a board since your last claim on
it ended (#84): who held it since, what they said when they released it,
and actions on it (or on hardware it shares) outside their claims.

- **Claim text.** A `reason` or `agent_name` with a lone surrogate,
  which has no UTF-8 form, is refused: `invalid_claim_text`,
  with `field`; nothing is claimed. So is the `reason` of
  `request_sbc_release` and `force_release_sbc`.
- **Custody identity.** `custody_id` (at most 128 characters; a bad one
  is `invalid_custody_id` and nothing is claimed) names you for custody;
  it grants no claim rights. The default is your session: over stdio
  the session ID; over HTTP the session ID plus
  `#<first 16 hex of SHA-256 of the mcp-session-id>` (the
  mcp-session-id itself is never shown, only a digest of it), so two
  connections under one API key are different holders while claim
  checks treat them as one user. On a board, `claim_sbc`'s `custody`
  and a bare `get_custody` report for:
  1. the board's open claim, when it is yours (this stdio session; over
     HTTP, this connection): its `custody_id`, whatever you pass, so
     your own claim is never another holder to you (a `note` says a
     different `custody_id` was not applied);
  2. else the `custody_id` passed to `claim_sbc`;
  3. else the `custody_id` you last used on that board;
  4. else the default.

  Remembered, per board and per session (HTTP: connection): the
  `custody_id` of your last `claim_sbc` there that claimed or found the
  claim held, kept by a bare `claim_sbc` (which also claims with it)
  and reset only by passing another one, or the default itself.
  Another connection under the same API key gets `already_claimed` on
  your claim, reported for its own identity; a release statement it
  gives is recorded on the held claim.

  After a restart of the HTTP server your claim is still open and
  yours, but you are on a new connection. Call `claim_sbc` again (or
  `renew_sbc_claim`): the first connection to do so adopts the claim and
  its `custody_id`, and it is no other holder to you, until and after
  its release. Until then a bare `get_custody` lists it as another
  holder. A connection that passes another `custody_id` or `agent_name`
  than the claim's doesn't adopt it, nor does a second one (D025).
  Passing the same `custody_id` each time is the sure way to keep one
  identity.
- **`claim_sbc`'s `custody`.** `activity_since_your_release`,
  `baseline` (when your last claim ended) and `history_complete` (false
  without such a claim, or when it is older than the history kept:
  assume anything happened); with activity also `holders_since` (at
  most 5), `actions_since`, `last_fingerprint` and a `warning` when the
  last holder left the board broken or ended without a statement
  (expired, force-released, or `session-lost`: its server exited or died
  with the claim held). It is kept under 1.5 KB: a long holder
  `custody_id` is shortened there, keeping its start and its last 16
  bytes with a "…" between; `get_custody` has everything, ids in
  full. If the custody lookup fails after the claim was made, the
  claim still stands and `custody` is `{"error": ..., "message": ...}`.
- **Declared changes.** Every holder in `holders_since` carries the
  changes it declared with `record_change`, in the order declared, as
  `changes`. `get_custody` lists them all, each `{category,
  description, revert_hint, recorded_at}` (an empty list for a holder
  that declared none). `claim_sbc`'s compact block has `changes` only
  on holders that declared some, as `{category, description,
  revert_hint}` (the hint only when set) with the texts shortened, or
  as their count (an integer) when the texts don't fit the 1.5 KB; a
  holder's texts become a count before any holder is left out. The
  CLI (`labctl record-change`) and REST (`POST
  /api/claims/<sbc>/changes`) declare them too. Changes are kept, and
  pruned, with their claim.
- **Release statement.** `release_sbc` takes `summary` (at most 2048
  bytes), `functional_state` (what the board does at power-on, 1024),
  `functional` (`yes`, `no` or `unknown`, the default) and `fingerprint`
  (string keys and values the next holder can check: at most 32 keys,
  2048 bytes). labctl adds the state it recorded (power, relays, SD card
  position, image flashed, with its sha256 when it was an uploaded image
  flashed as uploaded; nothing is probed). The card's position and image
  come from what was done since the board got its SDWire; assigning it
  the same SDWire again doesn't reset them. A bad statement is refused
  (`invalid_release_statement`, with `field`) and nothing is released.
- **`get_custody`** returns the full record, plus `sbc_name`: every
  holder since your baseline, or since the retention horizon without
  one (thousands on a busy board you never claimed; pass `since` to
  narrow it, there is no paging). It also has `actions_by_period`: the
  actions of `actions_since` placed in time, newest first, one entry per
  period with actions, `{from, to, during, actions}` (`actions` shaped
  as `actions_since`). The periods are each holder's window (`during`
  true: actions by others while it held the board) and the gaps around
  them; `to` null is now, and a `from` null is the start of the record
  (the retention horizon, without a baseline). An action whose recorded
  time can't be read (a damaged activity row) counts too, whoever made
  it, since labctl can't tell when it was: it is in one more period,
  last, from the start to now with `time_unknown: true`; the web page
  shows it as "Outside any claim". (A damaged time
  that sorts, as text, before the start is taken as older.) Summed over
  the periods, the counts are `actions_since`'s. The web dashboard's custody card
  (#87) shows the same full block for nobody's custody
  (`ResourceManager.get_custody(..., board_history=True)`: every claim in
  the window a holder, since the retention horizon), which equals this
  record for a `custody_id` with no claim on the board. Without a
  `custody_id` (or with a blank one) it reports by the rule above
  (steps 1, 3 and 4; a refused claim, or a claim on another board,
  changes nothing remembered). An
  unauthenticated HTTP request without an MCP session header gets the
  default unless it holds the board's claim. A blank `since` is no
  `since`. Errors:
  `unknown_sbc`, `invalid_custody_id`, `invalid_since` (also for a
  `since` too far out to compare, such as year 1 or 9999 with an
  offset). The CLI (`labctl custody <sbc> [--json]`) and REST (`GET
  /api/claims/<sbc>/custody`) show the same record. Without a custody
  ID they report for yours by step 1, then their default: your open
  claim's `custody_id` when you hold the board (the CLI: this user's
  CLI claim; REST: the same claim session), else `cli:<user>` or
  `api:<user>`. They remember nothing between calls.
- **Acknowledgement (opt-in per board).** On a board with
  `custody_ack_required` (off by default; `update_sbc`, `labctl edit
  --custody-ack-required`, the REST SBC update, the web edit form), a
  claim is refused while the board's most recent release statement
  says `functional: no`, unless it passes `acknowledge_nonfunctional:
  true`. Only a statement clears it: a later release with `yes` or
  `unknown` (a plain release is `unknown`); a claim that expired, lost
  its session or was force-released neither triggers nor clears it.
  Everyone acknowledges, the holder that released `no` included; a
  call that finds you already holding the board is not refused. The
  refusal is `{"error": "nonfunctional_unacknowledged", "message",
  "sbc_name", "last_release": {claim_id, agent_name, custody_id,
  released_at, functional_state}, "custody"}` (REST: 409), recorded as
  `claim_refused` (reason `nonfunctional_unacknowledged`); nothing is
  claimed. An acknowledged claim's result has
  `acknowledged_nonfunctional: true` and its activity row records the
  acknowledgement. With the setting off nothing changes and the flag is
  ignored (D018).
- **With claims disabled** (`claims.enabled: false`) `claim_sbc` makes
  no claim, so it sets no new baseline: `activity_since_your_release`
  stays true unless an older claim of yours is the baseline. Claims
  still in the table from before show as holders, alongside the
  actions.

Custody reports only activity recorded through labctl: not changes over
SSH to the board's OS, direct ser2net connections, or at the bench.
"No activity" means none on record; compare the last fingerprint with
the board before relying on what you remember.

### Tool Return Values

All tools return strings. Success messages are plain text, structured data is
returned as formatted JSON. Errors are prefixed with "Error:" or returned as
structured JSON with an `"error"` field (claim conflicts).

#### Result shapes

The same result can reach an agent in two forms, depending on the client:

- **Text blocks**: the first is the tool's own text. A second, when there
  is something to say about the caller's claims, is a JSON object with
  `claim_status` and `claim_warnings`
  ([above](#claim-status-and-warnings-in-results)).
- **A structured copy** of the same data, which some clients (Claude
  Code) show in place of the text blocks:
  `{"result": "<the tool's text>", "claim_notices": {"claim_status": ...}}`.
  `claim_notices` is there only when the second block is. `result` is a
  string, also when the text is JSON: parse it again.

`sdwire_cat` is the one tool without a structured copy, so that a read of
up to 4 MiB isn't sent twice
([Large files on the card](#large-files-on-the-card)). Its JSON is always
the first text block, and its claim status only in the second. So look
for `claim_status` and `claim_warnings` in whichever you get: under
`claim_notices`, or in the second text block.

### Argument types

Text arguments arrive exactly as sent, text that looks like JSON
(`{"a": "b"}`, `[1, 2]`, `null`) included. Leave an optional one out, or
send `""`, for "not given"; a JSON `null` is refused. Three keep a meaning
for `""`: `update_sbc`'s `project` and `description` (it clears them) and
`data_hex` of `serial_send` and `serial_expect_send` (no bytes).

Booleans are JSON `true` or `false` only. Strings (`"true"`, `"yes"`,
`"1"`) and numbers are refused, as is `null` except for `update_sbc`'s
`custody_ack_required` and the `newline` of `serial_send` and
`serial_expect_send`, where it means "not
given". A refusal is the SDK's validation error naming the argument, and
the tool doesn't run.

**For new tools** (D023): declare text as plain `str` (optional: `= ""`)
and booleans as `StrictBool`.
`tests/integration/test_mcp_strict_args.py` fails otherwise.

## Prompts (Guided Workflows)

Prompts are reusable instruction templates that guide the AI through multi-step
workflows.

### `debug_sbc`

**Parameters:** `sbc_name`

Guides the assistant through debugging an unresponsive SBC:
1. Check SBC state via `lab://sbcs/{name}` resource
2. Check power via `lab://power/{name}` resource
3. Run health check via `run_health_check` tool
4. Take corrective action based on findings (power cycle, etc.)

### `lab_report`

**Parameters:** (none)

Generates a comprehensive lab status report:
1. Read `lab://status` for all SBCs
2. Read `lab://serial-devices` for USB adapters
3. Read `lab://ports` for port assignments
4. Compile summary with issues and recommendations

## Example Interactions

### Checking lab status

> "What's the status of my lab?"

The assistant reads `lab://status` and reports which SBCs are online, offline,
or in error state, along with power information.

### Debugging an SBC

> "My Jetson Nano isn't responding"

Using the `debug_sbc` prompt, the assistant:
1. Reads `lab://sbcs/jetson-nano-2` — sees status is "offline"
2. Reads `lab://power/jetson-nano-2` — sees power is ON
3. Calls `run_health_check(sbc_name="jetson-nano-2")` — ping fails
4. Calls `power_cycle(sbc_name="jetson-nano-2")` — reboots the board
5. Waits, then re-checks health — SBC comes back online

### Adding a new board

> "Add a new Raspberry Pi to the lab for the SmartHub project"

The assistant calls:
1. `add_sbc(name="rpi-5", project="SmartHub", description="Raspberry Pi 5")`
2. `set_network_address(sbc_name="rpi-5", address_type="ethernet", ip_address="192.168.4.110")`
3. `assign_power_plug(sbc_name="rpi-5", plug_type="kasa", address="192.168.4.140", index=3)`

## Security Considerations

The MCP server can do anything the lab can: power boards on and off, flash
and rewrite SD cards, type into serial consoles, drive actuators and edit
the inventory. An AI agent connected to it should be treated like a
colleague with a shell on the lab host, and the controls below exist to
keep its mistakes (and anyone who reaches the endpoint) contained. Design
decisions: D011, D012, D014 in [`DECISIONS.md`](DECISIONS.md).

| Layer | What it does | Default | Configure |
|---|---|---|---|
| Transport | stdio: only the local user running the client. HTTP: loopback unless authenticated; [TLS](#tls) optional | stdio / `127.0.0.1`, plain HTTP | `--http`, `--host`, `--cert`/`--key` |
| [Authentication](#authentication) | HTTP requests need a web user's API key as a bearer token; sessions, claims and confirm tokens are per user | off (`auth.enabled: false`) | `auth.enabled`, `auth.users[].api_key` |
| [Host header checks](#host-header-checks) | Rejects unexpected `Host`/`Origin` (DNS rebinding) | loopback names | `mcp.allowed_hosts`, `mcp.allowed_origins` |
| [Destructive confirmation](#confirmation-for-destructive-tools) | 24 destructive tools act only on a second call with a single-use token | on | `mcp.confirm_destructive`, `mcp.confirm_exempt` |
| [Host file allowlist](#host-file-access-allowlist) | Tools may only read/write host files under listed directories, opened without following symlinks | deny all | `mcp.allowed_read_paths`, `mcp.allowed_write_paths` |
| [SD card reads](#large-files-on-the-card) | One `sdwire_cat` call returns at most this much content, as encoded; larger files are read in parts or hashed | 4 MiB | `mcp.max_read_mb` |
| [Image uploads](#uploading-images) | `PUT /images/<name>` into one directory: bare names, size and free-space limits, atomic replace, only the uploader or an operator replaces or deletes | off | `mcp.upload_dir`, `mcp.max_upload_mb` |
| Privileged actuator tools | `actuator_add/remove/set` (raw actuator access, bypassing bindings) | off | `mcp.allow_admin_actuator_ops` |
| Claims | An agent's claim on a board blocks other agents' calls that operate or reconfigure it; only operators may force-release; optionally, changing a board requires claiming it | on (`require_claim` off) | `claims.*`, `auth.users[].role` |
| Serialization | One tool call that touches hardware (and hardware-reading resource) at a time; a `boot_test` counts only while it deploys or power-cycles, and has its board to itself | always | — |
| Audit | Every change, hardware actions included, is recorded with the actor (`<session>[:<user>]`) and the agent name given to `claim_sbc` | always | `labctl activity tail` / `export`, web `/activity` page |
| systemd unit | `ProtectSystem=strict`, `ProtectHome=yes`, `PrivateTmp=yes`: on disk, only `/var/lib/labctl` is writable, plus private `/tmp` and `/var/tmp` and the host's shared `/dev` (including `/dev/shm`). Devices are outside this: SD cards are written through the SDWire `sudo` rules (`dd`, `mount`, `partprobe`; D008b), serial ports through group permissions | as shipped | `config/systemd/labctl-mcp.service` |

Every tool and resource is classified (read / db-write / shared-resource /
system-write / hardware / destructive) in
[`docs/OPERATIONS.md`](OPERATIONS.md), alongside the CLI commands.

**Known limits** (by design, for now):

- No read-only tier: any client that can connect can call every tool
  (#7; [`OPERATIONS.md`](OPERATIONS.md) documents the classes only).
- Without auth, all HTTP clients share one identity, so claims and confirm
  tokens don't tell them apart; anyone with local access to the port can
  call every tool.
- Without `--cert`/`--key` the server speaks plain HTTP. Beyond the local
  host, turn TLS on, or use an SSH tunnel or a TLS-terminating reverse
  proxy, and enable auth **before** adding a proxy: a proxy that forwards
  `Host: 127.0.0.1` can't be detected.
- The CLI is not restricted by any of the `mcp.*` settings; it runs with
  the invoking user's permissions and asks for confirmation on a terminal
  (`--yes` to skip).
- API keys are stored in plain text in the config files
  (`/etc/labctl/config.yaml` and the service copy
  `/var/lib/labctl/.config/labctl/config.yaml`); `install-services.sh` and
  `update.sh` make both mode `640`, readable only by root/`labctl` and the
  `labctl` group. Anyone in that group can read every key.
- The host file allowlist assumes `fs.protected_hardlinks=1` (the default
  on Ubuntu and Debian). `images/` is group-writable (and not sticky), and
  a hard link can't be told from the file it points to by resolving its
  path. The process that opens an image reads it with its own rights: the
  HTTP service as the `labctl` user, a stdio MCP server as whoever started
  it. With the protection off, a `labctl` group member could hard-link
  into `images/` (or swap an existing image for) a file that process's
  user can read and they can't, on the same filesystem, and have it
  flashed or copied onto an SD card they can read. Check it with
  `sysctl fs.protected_hardlinks` (deployment checklist item 4). The same
  setting also limits what the install script's `chown -R` of
  `/var/lib/labctl` can be tricked into (#19).
- The SD card mux position can't be read back from the SDWire; labctl
  infers it from whether the card reader sees media (a forced probe, via
  `sudo -n dd`). The read tools `sdwire_ls`/`cat`/`hash`/`info` and their CLI
  counterparts use it to decide whether to read the card in place or
  borrow it; when the first probe finds no card they probe again 1 s
  later, since a card switched moments ago may still be initialising.
  After switching a card to the host, the MCP tools, `sdwire host` and
  the CLI `cat`/`hash` wait for it to become readable, probing every
  0.5 s for up to 10 s (the CLI warns when it doesn't show up, then reads
  anyway); the CLI `ls`/`info` wait a fixed 2 s. When a probe can't tell (no sudo
  rule for `dd`, a timeout), labctl falls back to the kernel's cached
  size, which is only refreshed when the kernel next checks the reader:
  every couple of seconds if removable-disk polling is on, otherwise not
  until the device is next opened. So a switch made at the same moment by
  another process can be misjudged. Claims guard against that between
  different identities: each stdio MCP server, each CLI session and,
  with HTTP auth on, each user is one (all clients of one unauthenticated
  HTTP server share one). An agent working on a board should hold its
  claim, which stops other identities (CLI users unless they override)
  from switching its card. Claims don't stop tools outside labctl such as
  `sd-mux-ctrl`.

### Deployment checklist

1. Leave `--host` at `127.0.0.1` unless clients must connect from other
   machines; prefer an SSH tunnel to opening the port.
2. For any shared or remote use, set `auth.enabled: true`, give each person
   or agent their own user and `api_key` (`labctl user generate-key`), and
   add the `Authorization: Bearer <api_key>` header to their MCP client
   ([Connecting Claude Code agents](CLAUDE_CODE_AGENTS.md)). Clients on
   other machines should connect over [TLS](#tls) (or a tunnel).
3. Behind a reverse proxy: terminate TLS there, keep the server on
   loopback, and list the public name in `mcp.allowed_hosts`.
4. List the directories MCP tools may use in `mcp.allowed_read_paths`
   (images, files to copy) and `mcp.allowed_write_paths` (boot-test
   output, console captures); nothing is allowed until you do. The install script creates
   `/var/lib/labctl/images` and `/var/lib/labctl/output` for this, and
   fresh installs' example config lists them; existing installs must add
   them (`update.sh` prints the lines). Check that
   `sysctl fs.protected_hardlinks` prints `1`: the allowlist relies on it
   (see Known limits).
5. Keep `mcp.confirm_destructive` on; exempt only tools you have to
   (e.g. `serial_send` for heavy console work).
6. When several agents share boards, keep claims on (`claims.enabled`, the
   default) and ask agents to claim before working. Over HTTP, claims only
   tell agents apart when auth is enabled (each user is a claimant).
7. Review the audit trail (`labctl activity tail` / `labctl activity
   export`, or the web `/activity` page) after
   unattended runs.

`scripts/update.sh` reports missing allowlist settings (item 4) before
restarting. After the restart it shows `labctl-mcp`'s journal lines from
that restart: the auth mode (item 2: `MCP HTTP: API keys required` /
`no authentication`, with a reminder about the `Authorization` header
whenever keys are required) and startup warnings, which the server logs
whatever `log_level` says. For any service that failed to start, it shows
that service's log since the restart.
To check a config change without restarting, run the check as the
service's user, which may read files you can't:
`sudo -u labctl /opt/labctl/venv/bin/labctl -c /etc/labctl/config.yaml mcp --http 8080 --check`.

### Confirmation for destructive tools

Tool annotations (`destructiveHint` etc.) are only hints a client may
ignore, so the server enforces confirmation itself. By default every tool
annotated destructive (power off/cycle, flashing, SD file changes,
`sdwire_to_host`, `serial_send`, `serial_expect_send`, `boot_test`, deleting records and
images, raw actuator and binding verbs, recovery, force release: 25
tools) is a two-step call:

1. Called normally, it **does nothing** and returns a plan:
   ```json
   {"status": "confirmation_required", "tool": "power_off",
    "action": "Power off SBC", "arguments": {"sbc_name": "pi-5-1"},
    "confirm_token": "…", "expires_in_seconds": 120, "message": "…"}
   ```
   `action` is the tool's title. `serial_send` and
   `serial_expect_send` add a `will_do` object
   with the exact bytes they will write (`bytes_hex`, `byte_count`).
   `power_cycle`, `enter_recovery`, `exit_recovery`, `boot_test` and
   `sdwire_update` with `reboot=true` add `will_do.cycle_delay_seconds`,
   the delay they will wait between off and on, and `cycle_delay_source`,
   where it came from (the largest minimum among the boards on the
   outlet, as for `power_cycle`, is the default and the minimum). An out-of-range
   `delay` or stored delay refuses the call here, with no token. The token
   is bound to that plan: if it differs when you confirm (say the stored
   delay was changed), the call is refused (`confirmation_failed`) and
   you ask for a new plan.
2. Called again with **the same arguments** plus `confirm_token`, it acts.

Tokens are random, single-use, expire after 120 s, and are bound to the tool
and its exact arguments (defaults included); over authenticated HTTP they
are also bound to the user they were issued to. A token used for a different
call or by a different user, used twice, or expired returns
`confirmation_failed` and does nothing.
These tools show an extra optional `confirm_token` parameter in their
schema, and their description ends with a note starting "DESTRUCTIVE. By
default this requires confirmation".

```yaml
mcp:
  confirm_destructive: true      # default; false turns the step off
  confirm_exempt: [serial_send]  # tools that skip it, e.g. for console work
```

With the step turned off or a tool exempted, the **first call acts
immediately**. Clients should never call a destructive tool "to preview":
if the response is not `status: confirmation_required`, the action was
performed. Only an explicit `false` disables the step (a blank value keeps
it on), and unknown names in `confirm_exempt` are logged at startup.

### Host file access (allowlist)

Some tools take paths on the **host** machine: `flash_image` (`image_path`,
`post_flash_copies` sources), `sdwire_update` (`copies` sources) and
`boot_test` (`image`, `output_dir`) and `serial_capture_start` (`path`). Over MCP these are **denied unless
allowlisted** in `config.yaml`:

```yaml
mcp:
  allowed_read_paths:          # images, files to copy onto SD cards
    - /var/lib/labctl/images
  allowed_write_paths:         # boot_test output_dir, serial_capture_start
    - /var/lib/labctl/output
```

- Host paths must be absolute. They are resolved (symlinks and `..`) before
  the check, so a link or `../` inside an allowed directory cannot reach
  outside it. The checked file is then opened immediately, without
  following any symlink on its path, and everything after that (flashing,
  copying, writing boot-test output) uses that open handle, never the path.
  Swapping a file or directory for a symlink after the check has no effect,
  and raw images are streamed into `sudo dd` rather than opened by root.
  The image format and the copied file's name follow the path you gave: a
  symlink `latest.img.xz` -> `build-4711` is still flashed as xz, and
  `Image` -> `Image-6.1.55` copied into a directory lands as `Image`.
- A bare name with no `/` (`sdcard.img`, or `zImage:zImage` as a copy)
  means that file in `mcp.upload_dir`; see
  [Uploading images](#uploading-images). The allowlist still applies to
  it, so `upload_dir` must be inside `allowed_read_paths`. Dot files there
  (uploads still in progress) can't be read, and tools never write into
  `upload_dir` (a `boot_test` `output_dir` or a capture there is refused), even if it
  is also in `allowed_write_paths`.
- Paths on the SD card itself (`dest`, `renames`, `deletes`, and the
  `sdwire_ls`/`sdwire_cat` `path`) are not host paths and are not affected.
- The CLI is not restricted: it already runs with the invoking user's
  permissions.
- `scripts/install-services.sh` creates both default directories
  (`labctl:labctl`; `images/` mode `2775` so members of the `labctl` group
  can drop images in; `output/` mode `3775`, sticky, so they can't replace
  the service's run files). Boot-test run files are written with
  `O_NOFOLLOW`, so a symlink planted in `output/` is refused, not followed.
  Fresh installs get the config above from
  `config/labctl.yaml.example`. On existing installs `scripts/update.sh`
  creates the directories and prints the config to add; it never edits
  config files.
- The systemd unit already confines the service: `ProtectSystem=strict`
  with `ReadWritePaths=/var/lib/labctl`, and `ProtectHome=yes`.

### Uploading images

A tool's arguments are text the model writes out, so an image can't be
passed to a tool. Clients upload it over HTTP to the MCP server itself,
with their own shell and the same API key, and then pass its bare name to
`flash_image`, `sdwire_update` or `boot_test`. That lets an agent build on
one machine and flash on the lab host with only the MCP connection
between them.

```yaml
mcp:
  upload_dir: /var/lib/labctl/images    # empty (default): uploads off
  allowed_read_paths: [/var/lib/labctl/images]
  # max_upload_mb: 8192                 # per upload
```

```bash
curl --fail-with-body -T build/sdcard.img \
  -H "Authorization: Bearer $LABCTL_API_KEY" \
  "https://lab.example.com:8080/images/sdcard.img?sha256=$(sha256sum build/sdcard.img | cut -d' ' -f1)"
```

- `PUT /images/<name>` on the HTTP transport's port, next to `/mcp`. The
  route checks the API key (when auth is on) and the `Host`/`Origin`
  headers as `/mcp` does. stdio servers have no upload route. A stdio
  session runs on the lab host, though, so it can pass an image's
  absolute path inside `mcp.allowed_read_paths` directly (add a build
  directory there to use it in place), copy the image with its shell into
  `upload_dir` (to a unique temp name, then `mv` it into place) and pass the bare
  name, or upload to the host's HTTP service if it uses the same
  `upload_dir`. The last two need `upload_dir` inside
  `allowed_read_paths`, and all three assume the client starts `labctl
  mcp` on the lab host (not over ssh). Over stdio, `list_images` spells out these
  alternatives with this server's paths.
- Names are 1-128 letters, digits, `.`, `_`, `+` or `-`, starting with a
  letter or digit: no paths.
- `Content-Length` is required (`curl -T` sends it). Bodies over
  `mcp.max_upload_mb`, or that would leave less than 1 GiB free on the
  file system (counting what uploads in progress still have to write),
  are refused before anything is written.
- The body goes to a temp file (mode `600`), renamed into place (mode
  `644`, writable by the service only) only when complete and, with
  `?sha256=HEX`, only if the checksum matches. A failed upload stores
  nothing, and a tool already reading the old image keeps reading it.
- An existing image is replaced only with `?overwrite=1`, and only by the
  user who uploaded it or an operator. Files put in the directory another
  way (scp, the CLI), or changed since they were uploaded, have no
  uploader, so only operators may replace them. `delete_image` follows
  the same rule.
- Uploads (accepted or refused) and deletions are in the activity log
  (`image_upload`, `image_delete`). The `images` table (schema v10)
  records each upload's user, size and SHA-256; `list_images` shows them.
- Responses are JSON: `201` (new) or `200` (replaced) with `name`, `path`,
  `size`, `sha256`, `replaced`; errors carry `error` and `message`:

  | Status | `error` |
  |---|---|
  | `400` | `invalid_name`, `invalid_sha256`, `invalid_length`, `length_mismatch` (body longer or shorter than `Content-Length`), `disconnected` |
  | `401` | `unauthorized` (no valid API key, when auth is on) |
  | `403` | `not_owner`, `uploads_disabled` |
  | `409` | `exists` (add `?overwrite=1`), `not_a_file` |
  | `411` | `length_required` |
  | `413` | `too_large` |
  | `422` | `sha256_mismatch` |
  | `500` | `upload_dir_unavailable`, `upload_failed` |
  | `507` | `insufficient_space` |

  A rejected `Host` header gets a plain-text `421`, a rejected `Origin` a
  plain-text `403`, as on `/mcp`. `delete_image` returns these errors
  as `Error: <message>` text (an unknown name: `no image named …`).

## Troubleshooting

### Server won't start

Check that the `mcp` package is installed:
```bash
python -c "import importlib.metadata as m; print(m.version('mcp'))"
```

### Tools return "SBC not found"

The MCP server reads from the same database as the CLI. Ensure the config
file is accessible and `database_path` points to the correct database.

### Power operations fail

Kasa devices require credentials in the config file:
```yaml
kasa:
  username: "your-tplink-email"
  password: "your-tplink-password"
```

### Logging

In stdio mode, all logs go to stderr. To see debug output:
```bash
LABCTL_LOG_LEVEL=DEBUG labctl mcp 2>mcp-debug.log
```
