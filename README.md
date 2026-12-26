# Embedded Lab Control (labctl)

Centralized management system for embedded development lab resources. Provides deterministic USB serial access, power control and measurement, SD card multiplexing, relay-driven board straps, and resource tracking for multiple single-board computers (SBCs), with a web UI, REST API, and MCP server for AI agents.

## Features

- **Deterministic USB Serial Naming** - udev rules create stable `/dev/lab/<sbc>` symlinks
- **Remote Serial Console** - TCP access via ser2net with multi-client support
- **Smart Plug Power Control** - Supports Tasmota, Kasa, and Shelly devices
- **Power Measurement** - Watts at the wall from metering plug outlets (Kasa HS300, KP115, EP25): the monitor daemon keeps the readings, and you get a board's energy over any window, a ~3 Hz watch for benchmarks, and `labctl power measure` to time a run or a command ([details](#power-control))
- **SD Card Multiplexing** - SDWire control: switch the card between host and board, flash images, and list, read, copy or delete files on its partitions without touching the card
- **USB Relay Actuators** - Drive board straps and buttons (recovery mode, boot select, reset) through LCUS-1 relays bound per board; `pre_power` straps are driven to their desired state before every power-on
- **Boot Testing** - Optionally deploy a file to the SD card, then power-cycle N times, and count the boots that print an expected pattern
- **Web Dashboard** - Browser-based monitoring and control
- **REST API** - Programmatic access to all features
- **Health Monitoring** - Automated ping, serial, and power checks
- **Activity Stream** - Unified audit trail with CLI tailing, live web feed, and API queries
- **Hardware Claims** - Exclusive-access coordination for long-running SBC workflows
- **Device Custody** - On claiming a board, what labctl recorded about it since your last claim: who held it, the changes they declared, the state they say they left it in and its fingerprint; boards can opt in to requiring an acknowledgement before a board left broken is claimed (recorded activity only: changes over SSH or at the bench aren't seen)
- **Session Logging** - Capture serial output with rotation and compression
- **Authentication** - Session-based web login and API key auth (optional, disabled by default)
- **MCP Server** - AI assistants manage the lab over stdio or HTTP, with optional API-key auth and TLS, and two-step confirmation for destructive tools
- **Claude Code Skill** - a bundled `/deploy-and-test` skill orchestrates build, deploy, boot, and serial capture over MCP; `labctl skill install` sets it up ([details](#claude-code-skill-deploy-and-test))

## Installation

### Prerequisites

- Linux, Python 3.10+. Some extras need newer Python: Kasa devices that use
  KLAP v2 authentication need 3.11+ (`python-kasa` 0.12), and the `sdwire`
  extra installs nothing below 3.12 (SDWire commands then say so).
- `ser2net` for remote serial consoles (`sudo apt install ser2net`).

### Install from PyPI

The distribution is `embedded-lab-control`; the command is `labctl`.
With [pipx](https://pipx.pypa.io/) (its own virtual environment, `labctl`
on your `PATH`):

```bash
pipx install "embedded-lab-control[web,mcp,kasa,sdwire,actuators]"
```

or with pip, in a virtual environment:

```bash
python3 -m venv ~/.venvs/labctl
~/.venvs/labctl/bin/pip install "embedded-lab-control[web,mcp,kasa,sdwire,actuators]"
```

Pick the extras you need; the core package (SBC records, serial ports,
ser2net, Tasmota and Shelly plugs, claims) needs none:

| Extra | Enables | Installs |
|-------|---------|----------|
| `web` | `labctl web`: dashboard and REST API; `labctl user hash-password`, `add` and `verify` (password hashing for web logins and API-key users) | Flask, Flask-SocketIO |
| `mcp` | `labctl mcp`: MCP server for AI tools | `mcp` SDK 2.x |
| `kasa` | TP-Link Kasa plugs and strips | `python-kasa` (0.12+ on Python 3.11+, 0.7.7 on 3.10: no KLAP v2), plus `tzdata` on 3.10 |
| `sdwire` | SDWire SD card muxes (`labctl sdwire ...`) | `sdwire`, Python 3.12+ only |
| `actuators` | USB relay boards (LCUS-1) | `pyserial` |

A command whose extra is missing says which one to install, e.g.
`pip install "embedded-lab-control[web]"`, or with pipx,
`pipx inject embedded-lab-control "flask>=3.0" "flask-socketio>=5.0"`.

labctl runs on built-in defaults; to configure it, start from
[`config/labctl.yaml.example`](https://github.com/johnjezl/Embedded-Lab-Control/blob/main/config/labctl.yaml.example) (also in the
source distribution) saved as `~/.config/labctl/config.yaml` (see
[Config file search order](#config-file-search-order)).

The PyPI package is the CLI and services' code only. The shared,
system-wide install with systemd services (`scripts/install-services.sh`)
runs from a git checkout; see [Systemd Services](#systemd-services).

### Install from source

```bash
# System packages
sudo apt install python3-venv ser2net

# Clone repository
git clone https://github.com/johnjezl/Embedded-Lab-Control.git
cd Embedded-Lab-Control

# Create virtual environment
python3 -m venv .venv
source .venv/bin/activate

# Install with the extras you need (see the table above)
pip install -e ".[web,mcp,kasa,sdwire,actuators]"

# Copy example config (a personal config; see "Config file search order")
mkdir -p ~/.config/labctl
cp config/labctl.yaml.example ~/.config/labctl/config.yaml
```

An editable install (`pip install -e`, or running with `PYTHONPATH=src`) is
development code: it won't upgrade an existing database's schema unless the
database's directory is listed in `LABCTL_ALLOW_DEV_MIGRATION`
(`:`-separated). For a database you keep, install with `pip install
".[...]"` (no `-e`), or set `LABCTL_ALLOW_DEV_MIGRATION=~/.config/labctl`
when you mean to upgrade it (#112). New databases are created either way.

### Serial device names

Deterministic `/dev/lab/<name>` serial names come from udev rules generated
from the adapters you register:

```bash
labctl serial discover                 # find adapters and their USB paths
labctl serial add board1-console 1-2.1 # name the adapter on USB path 1-2.1
labctl serial udev > 99-lab-serial.rules   # generate the rules
cat 99-lab-serial.rules                    # check: rules, not a message
sudo install -m 644 99-lab-serial.rules /etc/udev/rules.d/
sudo udevadm control --reload-rules && sudo udevadm trigger
```

The devices are `root:dialout 0660`: join `dialout` to open them directly
(`sudo usermod -aG dialout $USER`, then log in again). On a system-wide
install, `install-services.sh` makes the rules file writable by the
`labctl` group (`root:labctl 0664`), and members of that group can update
it with `labctl serial udev --install --reload`, without `sudo`; on such a
host use that instead of the `sudo install` above, which resets the file
to `root:root 0644`. Prefer `--install` wherever you can write the file:
it refuses to remove or re-point a link a board claimed by someone else
uses, while installing a file by hand checks nothing, so look at
`labctl claims list` first.

[docs/HARDWARE_MAP.md](https://github.com/johnjezl/Embedded-Lab-Control/blob/main/docs/HARDWARE_MAP.md) walks through finding USB
paths, registering adapters, installing the rules and troubleshooting.

### Config file search order

labctl uses the first of these that loads. A file in the search path that
exists but can't be loaded (bad YAML or a bad value) is skipped with a
warning, and the next one is used; a file named with `-c` or
`$LABCTL_CONFIG` is refused instead. `labctl web` and `labctl mcp --http`
refuse to start on any config that didn't load.

1. `-c/--config PATH` (only that file)
2. `$LABCTL_CONFIG`
3. `~/.config/labctl/config.yaml` (or `$XDG_CONFIG_HOME/labctl/config.yaml`)
4. `/etc/labctl/config.yaml`
5. Built-in defaults

> **Warning:** a personal `~/.config/labctl/config.yaml` wins over the shared
> `/etc/labctl/config.yaml`. On a system install, a personal config left over
> from a personal install silently points labctl at a different database than the
> services use. Remove it, or pass `-c /etc/labctl/config.yaml`. Either way,
> you must be in the `labctl` group: `install-services.sh` makes
> `/etc/labctl` readable only by it (`sudo usermod -aG labctl $USER`, then
> log in again). Without that, labctl can't read the shared config and falls
> back to the built-in defaults and a personal database. To write the
> services' database too, its file and directory must be writable by the
> group. A new install's database (`/var/lib/labctl/db/labctl.db`) is; move
> an older one there (see [Moving the database](#moving-the-database)), or
> run commands as `sudo -u labctl labctl ...`.

## Quick Start

```bash
# Add an SBC
labctl add rpi4 --description "Raspberry Pi 4"

# Assign its console serial port (type: console, jtag or debug)
labctl port assign rpi4 console /dev/lab/rpi4 --baud 115200

# Assign a power plug (Tasmota example)
labctl plug assign rpi4 tasmota 192.168.1.100

# View status
labctl status

# Connect to serial console
labctl console rpi4

# Control power
labctl power on rpi4
labctl power cycle rpi4 --delay 5

# Start web dashboard
labctl web --port 5000
```

## CLI Reference

Every command has `--help`. This section lists the commands; see
[docs/OPERATIONS.md](https://github.com/johnjezl/Embedded-Lab-Control/blob/main/docs/OPERATIONS.md) for what each one changes.

### Global Options

| Option | Description |
|--------|-------------|
| `-v`, `--verbose` | Enable verbose (DEBUG) output |
| `-q`, `--quiet` | Suppress non-essential output |
| `-d`, `--delay <seconds>` | Wait before executing the command (put it before the command name) |
| `-c`, `--config <path>` | Use this config file only (see [search order](#config-file-search-order)) |
| `--version` | Show the version and exit |

### Common Flags

| Flag | Description |
|------|-------------|
| `-y`, `--yes` | Skip the confirmation on destructive commands. The question is asked only when stdin is a terminal, so cron, CI, pipes and agents are never prompted. `remove`, `power-all`, `sdwire remove`, `serial remove` and `actuator remove` also ask on a terminal, but without one they refuse unless `-y` is given. |
| `--override-claim` | Act on a board another user has claimed (or that shares hardware with one). The override is recorded in the activity log. Without it, such commands refuse. |
| `--dry-run` | On `power cycle`, `sdwire flash` and `sdwire update`: print the plan and change nothing |

### SBC Management

| Command | Description |
|---------|-------------|
| `labctl add <name>` | Add a new SBC |
| `labctl remove <name>` | Remove an SBC |
| `labctl list` | List all SBCs |
| `labctl info <name>` | Show SBC details |
| `labctl edit <name>` | Edit SBC properties (--rename, --project, etc.) |
| `labctl edit <name> --custody-ack-required` / `--no-custody-ack-required` | Require (or stop requiring) an acknowledgement to claim the board after a release that said it was left not functional (default off) |
| `labctl edit <name> --cycle-delay N` | Per-SBC off→on delay in seconds (0–86400); the default and minimum for every power cycle of the board: `power cycle`, the reboot after `sdwire flash`/`update`, `boot-test`, recovery, and MCP/REST/web cycles. It also holds between a separate power-off and power-on: `power on` (every surface) waits out the rest of it. Without one, 3 s is the default and minimum. Boards sharing a plug outlet are cycled together, so the largest of their minimums applies, a board without a stored delay counting as 3 s (negative clears it) |
| `labctl network set <sbc> ethernet\|wifi <ip>` | Set an SBC's IP address (`-m` MAC, `-h` hostname); `network remove` deletes it |
| `labctl ssh <sbc>` | SSH to the SBC's configured IP (`-u` user) |
| `labctl status` | Show status overview |
| `labctl status --watch` | Continuous status monitoring |
| `labctl status --fast` | Skip live power probes; show the monitor daemon's cached power state |
| `labctl export [-f yaml\|json] [-o file]` | Export SBCs with their ports, network addresses, plugs and SDWires, plus serial adapters |
| `labctl import <file> [--update]` | Import an export file (skips existing SBCs unless `--update`) |

### Activity Stream

| Command | Description |
|---------|-------------|
| `labctl activity tail` | Show recent activity events |
| `labctl activity tail --follow` | Stream new activity events by polling the database |
| `labctl activity tail --actor <actor>` | Filter events by actor |
| `labctl activity tail --agent <name>` | Filter events by MCP agent name |
| `labctl activity tail --source <source>` | Filter events by source (`cli`, `mcp`, `api`, `web`, `daemon`, `internal`) |
| `labctl activity tail --result <result>` | Filter events by result (`ok`, `error`, `forbidden`, `interrupted`) |
| `labctl activity tail --sbc <name>` | Filter events for one SBC |
| `labctl activity export --format ndjson` | Export activity events as NDJSON |

Each event records who acted: `cli:<user>`, `web:<user>` / `api:<user>`, an
MCP session ID (`mcp-stdio:<pid>-<epoch>`, or `mcp-http:...:<user>`), or a
daemon (`daemon:monitor`, or `daemon:mcp` for the MCP server's claim sweep),
or `system` for a claim that ran out (`claim_expired`).
MCP events also carry the agent name the agent gave (`claim_sbc
agent_name=...`), shown as `name (session)`. Board status changes found by
health checks are not activity events; they are in each board's status
history (web `/sbc/<name>/history`, `GET /api/sbcs/<name>/history`).

Hardware actions are recorded however they were started (CLI, MCP, REST,
web): `power_on`, `power_off`, `power_cycle`, `enter_recovery` /
`exit_recovery`, relay actions, `sdwire_to_host` / `sdwire_to_dut`,
`flash_image` (image name and bytes written), `sdwire_update` (the files
changed), `serial_send` (size only, never the data, which can be a
password) and `boot_test` (runs and passes; `error` if it stopped early).
Boards sharing a plug outlet get the power event too, with `via` naming
the board that was switched. A failure is recorded with `result` `error`
and the message, and an action cut short (Ctrl+C) as `interrupted`. Reads
(serial capture, `sdwire ls`/`cat`/`hash`/`info`) are not recorded.

A call refused over a claim is recorded as `claim_refused` with result
`forbidden` (`--result forbidden`): who holds it, the board it is on (if a
board sharing the hardware), why (`claimed`, `claim_required`,
`not_operator` for an agent's force-release, `not_claimant` for releasing
or renewing someone else's claim) and what was attempted (the MCP tool,
`labctl` command or HTTP route). `power-all` records one for each board it
skips. A check that passes, a `--dry-run`, and a long call's keepalive
rechecks record nothing.

### Claims (Exclusive Access Coordination)

| Command | Description |
|---------|-------------|
| `labctl claim <sbc> -r "<reason>" [-d 2h] [--custody-id ID] [--acknowledge-nonfunctional]` | Claim exclusive access to an SBC (`--reason` is required); then prints what labctl recorded about it since your last claim on it ended. On a board with `--custody-ack-required`, a claim after a release that said `functional: no` is refused unless you pass `--acknowledge-nonfunctional` |
| `labctl release <sbc> [--summary T] [--functional-state T] [--functional yes\|no\|unknown] [--fingerprint KEY=VALUE ...]` | Release your active claim, with an optional statement for the next holder |
| `labctl record-change <sbc> --category CAT "description" [--revert-hint T] [--json]` | Declare a change you made to a board you hold (categories: software, boot, storage, firmware, config, hardware, other); the next holder sees it in its custody report |
| `labctl custody <sbc> [--since TS] [--custody-id ID] [--json]` | What labctl recorded about a board since your last claim on it ended, with each holder's declared changes (recorded activity only) |
| `labctl renew <sbc>` | Extend your active claim |
| `labctl force-release <sbc> -r "<reason>"` | Override: release the active claim, whoever holds it (yours too) |
| `labctl request-release <sbc> -r "<reason>"` | Politely ask the claimant to release |
| `labctl claims list` | List all active claims |
| `labctl claims show <sbc>` | Show the active claim on one SBC |
| `labctl claims history <sbc>` | Show released claim history for one SBC |
| `labctl claims expire` | Run one expiry/dead-session sweep (also prunes old released claims) |
| `labctl claims stats` | Show aggregate claim statistics |

A claim's deadline moves each time you use the board. Long operations
keep a claim you already hold alive while they run (CLI `boot-test`; MCP
`boot_test`, `serial_capture`, `sdwire_update`, `flash_image`) and never
claim a board for you. A boot test stops between runs once your claim is
lost or someone else claims the board, reporting `Result: INCOMPLETE,
...` (or `Result: STOPPED before the first run ...`) instead of a pass
rate; claim it for the whole test.

### SDWire (SD Card Multiplexer)

| Command | Description |
|---------|-------------|
| `labctl sdwire discover` | Scan for connected SDWire devices |
| `labctl sdwire add <name> <serial> [--type sdwire\|sdwirec] [--force]` | Register an SDWire device. Refused when no connected device has that serial number, or when discovery isn't available to check (`--force` registers it anyway, e.g. a device that isn't plugged in) |
| `labctl sdwire remove <name>` | Unregister an SDWire device |
| `labctl sdwire list` | List all registered SDWire devices |
| `labctl sdwire assign <sbc> <device>` | Assign SDWire to an SBC |
| `labctl sdwire unassign <sbc>` | Remove SDWire assignment |
| `labctl sdwire dut <sbc>` | Switch SD card to SBC (boot from SD) |
| `labctl sdwire host <sbc>` | Switch SD card to host (for flashing). Only when the plug reports the board off: refuses when it's on, has no plug, or its state can't be read (`--force` skips the check) |
| `labctl sdwire flash <sbc> <image>` | Power off, flash full image to SD card, power-cycle (`--no-reboot` leaves the SBC off). A board with no power plug is refused unless `--no-plug-ok` (you've made sure it is off). The write is stopped after `--timeout` seconds (default: 600 plus 1 s per MiB of image, 8 s per MiB of a .xz/.gz file, and at least 1800) or when the card takes no data for `--stall-timeout` seconds (default 90); if `dd` can't be confirmed stopped it says so ("the card may still be being written; don't switch or pull it") and waits, keeping your claim, until `dd` exits |
| `labctl sdwire update <sbc> -p N -c src:dest -r old:new -d file` | Power off, then copy, rename, or delete files on a partition (`--reboot` to power-cycle; without it the SBC is left off). No plug: as `flash` (`--no-plug-ok`) |
| `labctl sdwire ls <sbc> -p N [--path /] [--recursive] [--force]` | List directory contents on a partition. A card already on the host is read in place; otherwise the board must be confirmed off, as for `sdwire host` (`--force` skips the check) |
| `labctl sdwire cat <sbc> -p N --path /file [--encoding text\|base64\|hex] [--max-bytes N] [--offset N] [--length N] [--force]` | Read a file, or `--length` bytes from `--offset`, from a partition (as `ls`); refuses more than `--max-bytes` (default 1 MiB, or `--length` when that is larger) |
| `labctl sdwire hash <sbc> -p N --path /file [-a sha256|sha1|sha512|md5|crc32] [--offset N] [--length N] [--force]` | Hash a file, or a byte range of it, on this host in chunks, so any size works (as `ls`) |
| `labctl sdwire info <sbc> [--force]` | Show partition table and filesystem metadata (as `ls`) |

An SDWireC's serial number, as `sdwire discover` prints it, is built from its
USB port path (`20120501030900000.10.2`), because every SDWireC carries the
same serial number. It changes when the device moves to another USB port, and
labctl then no longer finds the registered device: move it back, or
`sdwire unassign` its SBC, `sdwire remove` it, `sdwire add` it with the new
serial number and `sdwire assign` it again.

Partition numbers are 1-based (e.g., `-p 1` for the first partition, which maps to `/dev/sdb1`).
`ls`, `cat` and `info` borrow the card: they switch it to the host and back,
and refuse while the SBC is powered on. The SDWire can't report which side
the card is on, so labctl infers it from whether the reader sees media
(probed again 1 s later when it finds none; if the probe can't tell, for
instance without a sudo rule for `dd`, the kernel's cached size, which can
lag). A switch by
another process at that same moment can be misjudged; claim the board
while you work on it.

SDWire operations shell out (via `sudo`) to `mount`, `umount`, `dd`, `sync`,
`partprobe`, `parted` and `blkid`. `dd`, `sync`, `mount`, `umount` and
`partprobe` run as `sudo -n` (all but `mount` also with no terminal), so they need
the rule below even from an interactive shell; a
write labctl stops is stopped through `sudo` itself (no `kill` or `timeout`
rule needed, D022). They do not use `sd-mux-ctrl`, and they do
not require a fixed privileged mountpoint such as `/mnt/sdwire`.

To reduce friction for interactive use and MCP/service flows, add a narrowly
scoped sudoers rule. Use its own file: `scripts/install-services.sh` rewrites
`/etc/sudoers.d/labctl`.
```bash
# Keeps any rules already in the file, and checks the result before installing it.
sudo sh -c 't=$(mktemp) && { [ ! -e /etc/sudoers.d/labctl-sdwire ] || cat /etc/sudoers.d/labctl-sdwire; } > "$t" && echo "<user> ALL=(root) NOPASSWD: /usr/bin/mount, /bin/mount, /usr/bin/umount, /bin/umount, /usr/bin/dd, /bin/dd, /usr/bin/sync, /bin/sync, /usr/sbin/partprobe, /sbin/partprobe, /usr/sbin/parted, /sbin/parted, /usr/sbin/blkid, /sbin/blkid" >> "$t" && visudo -cf "$t" && install -m 440 -o root -g root "$t" /etc/sudoers.d/labctl-sdwire; s=$?; rm -f "$t"; exit $s'
```

Keep this scoped to the exact commands above. `NOPASSWD` sudo is still privileged;
the point here is to allow SDWire workflows without granting broader root access.
`install-services.sh` and `update.sh` don't add it (granting root `dd` and
`mount` is your call), but they check whether the `labctl` service user and
you (the user who ran them with sudo; agents' stdio MCP servers run as you)
can run these commands without a password (as that user, sudo runs each
with `--version`, ignoring a cached login), and print the missing commands and
the rule. A rule that allows only certain arguments doesn't allow `--version`,
so the check reports it as missing; sudo logs each refused probe. Run the
check on its own with `sudo ./scripts/check-sdwire-sudo.sh labctl $USER`.

### Serial Device Management

| Command | Description |
|---------|-------------|
| `labctl serial discover` | Scan for connected USB-serial adapters |
| `labctl serial add <name> <usb_path>` | Register a USB-serial adapter |
| `labctl serial remove <name>` | Unregister an adapter (refused when a board someone else has claimed has a port on it; `--override-claim`) |
| `labctl serial list` | List all registered adapters |
| `labctl serial rename <name> <new>` | Rename an adapter |
| `labctl serial udev --install --reload` | Generate and apply udev rules (refused when they would remove or re-point a `/dev/lab` link a board someone else has claimed uses; `--override-claim`) |
| `labctl serial repair [--apply]` | Re-link port assignments to registered adapters (dry run by default) |
| `labctl serial capture <port> --timeout N --until <pattern>` | Capture serial output |
| `labctl serial send <port> <data> --capture N` | Send data (plus CRLF unless `--raw`) to a serial port |
| `labctl ser2net generate [--install] [--override-claim]` | Generate the ser2net config from the database. Without `--install`, ports with no TCP port are left out and the port each would get is shown; nothing is saved. `--install` first assigns and saves a TCP port for each such port (with `port assign`'s claim checks), then writes `ser2net.config_file` (default `/etc/ser2net.yaml`): atomically when labctl can create files in its directory (e.g. with sudo), otherwise rewritten in place. It refuses, saving and writing nothing, if such a port's board (or one sharing its console device) is claimed by another user, unless `--override-claim`; a port whose save fails is left out of the config and the command exits 1 |
| `labctl ser2net reload` | Restart the ser2net service |

### Boot Testing

| Command | Description |
|---------|-------------|
| `labctl boot-test <sbc> -i <image> -d <dest> -e <pattern> -r N` | Deploy a file to the SD card, then power-cycle N times and count boots that print the pattern |
| `labctl boot-test <sbc> --no-deploy -e <pattern> -r N` | Same, without deploying |
| `labctl boot-test ... --stop-on-failure` | Stop at the first failed run and leave the board as it is (exit 1 if a run failed) |

### Serial Console

| Command | Description |
|---------|-------------|
| `labctl port assign <sbc> <type> [device]` | Assign a `console`, `jtag` or `debug` port (`-a/--alias`, `-s/--serial-device`, `-t/--tcp-port`, `-b/--baud`) |
| `labctl port remove <sbc> <type>` | Remove a port assignment |
| `labctl port list` | List port assignments |
| `labctl port list --unassigned` | Show unassigned /dev/lab/* devices |
| `labctl ports [--all]` | List `/dev/lab` symlinks and their ser2net TCP ports; `--all` also lists USB serial devices (`/dev/ttyUSB*`, `/dev/ttyACM*`) no symlink points at |
| `labctl connect <alias\|sbc\|device>` | Connect by alias, SBC name, or device |
| `labctl console <sbc>` | Connect to serial console |
| `labctl log <sbc>` | Capture serial output to a log file until Ctrl+C (`-n N` to stop after N lines) |
| `labctl log <sbc> --follow` | Same, also echoing each line to the terminal |

### Power Control

| Command | Description |
|---------|-------------|
| `labctl plug assign <sbc> <type> <addr>` | Assign power plug (--index for strips) |
| `labctl plug remove <sbc>` | Remove the plug assignment |
| `labctl power on <sbc> [--no-wait [--reason TEXT]]` | Turn on (sets pre_power relays first; see below). If labctl switched the outlet off less than its cycle delay ago, it waits for the rest first and says how long; `--no-wait` skips that, recording how much was left and the reason |
| `labctl power off <sbc>` | Turn off |
| `labctl power cycle <sbc> [--delay N] [--dry-run]` | Off, wait, set pre_power relays, on. The delay is 0–86400 s (negative is an error); the default and minimum are the SBC's `--cycle-delay`, otherwise 3 s, or a larger one of a board sharing its plug outlet (smaller values are raised to it, with a warning naming that board). |
| `labctl power status <sbc>` | Check power state |
| `labctl power read <sbc> [--json]` | Watts, volts and amps at the board's plug outlet now (needs a metering plug: a Kasa HS300 outlet, KP115, EP25; see below) |
| `labctl power samples <sbc> --since T [--until T] [--samples] [--json]` | Energy, mean/min/max watts and coverage over a window, from the stored readings. `T` is ISO-8601 (UTC without an offset) or a time ago: `90s`, `10m`, `2h`, `1d` |
| `labctl power watch <sbc> [--minutes N] [--stop]` | Read the board's outlet about 3 times a second for N minutes (default 10); `--stop` ends your own watches |
| `labctl power measure <sbc> (--seconds N \| -- <command>)` | Watch the board, run for N seconds or run a command on this host, then print the window's energy; the command's exit status is passed on |
| `labctl power-all on/off` | Control all SBCs (claimed boards are skipped) |

**Power readings** (`labctl power read`, MCP `power_read`, `GET
/sbcs/<name>/power/reading`) come from the plug outlet's energy meter, so
they measure at the wall: the board, its power supply's loss, and any other
board on the same outlet (the result lists those as `outlet_shared_with`).
They run higher than on-board rail sensors such as `tegrastats`. Kasa
devices with a meter are supported (an HS300 refreshes its readings about
3 times a second and reads a steady 6 W load within about 1%); other Kasa
plugs, and Tasmota and Shelly plugs, return a `not_metering` error. Each
result carries `server_time`, labctl's clock: to time a workload, read it
just before and just after rather than using another machine's clock.

**Power over a window** (`labctl power samples`, MCP `power_samples`,
`GET /sbcs/<name>/power/samples`): the monitor daemon samples every
metering outlet about every 5 s and keeps the readings for 7 days
(`power_sampling` in the config). A watch (`labctl power watch`, MCP
`power_watch`, `POST /sbcs/<name>/power/watch`) raises one board's outlet
to about 3 readings a second for a while; the window query then returns
the energy in joules, mean/min/max watts and how much of the window the
readings cover (MCP_SERVER.md, "Power over a window"). `labctl power
measure` does the whole sequence for a timed run or a command:

```bash
labctl power measure jetson-nano-1 -- ssh jetson ./bench.sh
```

The dashboard shows each board's latest watts (refreshed every 5 s, from
the stored readings, never by asking the plug; ● marks a watched board).
`labctl monitor --no-power-sampling` runs the daemon without the poller.

Accuracy: the HS300 reports milliwatts but is a consumer meter. It is
steady to about 1% at 6 W; loads under a few watts are noisier, so prefer
windows of 30 s or more, and subtract an idle baseline measured in the
same session. Use `watts`, not volts × amps (the supply's power factor
makes them differ). Expect a ratio to on-board sensors such as
`tegrastats`, not a match: the wall includes the supply's loss and
anything else on the outlet.

### Relays, Bindings and Recovery

USB relays ("actuators") can drive board straps and buttons: recovery mode,
boot select, reset. An actuator channel is *bound* to an (SBC, purpose) pair.
Only the `lcus1_serial` driver is implemented so far; it needs the
`actuators` extra (pyserial).

| Command | Description |
|---------|-------------|
| `labctl actuator add <name> --driver lcus1_serial --device <path> --channels N` | Register a relay board |
| `labctl actuator list` / `probe <name>` / `remove <name>` | List, check reachability (read-only), or remove (with its bindings) |
| `labctl actuator set <name> <channel> open\|closed` | Drive a channel directly, for checking wiring |
| `labctl bind <sbc> <purpose> --actuator A --channel N --mode latch\|momentary [--phase pre-power]` | Bind a channel (`--pulse-ms` for momentary; `--active-when` for polarity) |
| `labctl unbind <sbc> <purpose>` | Remove a binding |
| `labctl bindings list [--target <sbc>]` / `status <sbc> <purpose>` | Show bindings and their desired vs. last state |
| `labctl bindings actuate\|release <sbc> <purpose>` | Assert or release a latch binding |
| `labctl bindings press <sbc> <purpose>` | Pulse a momentary binding |
| `labctl enter-recovery <sbc>` | Power off, wait, assert the `recovery_mode` binding, power on |
| `labctl exit-recovery <sbc>` | Same, releasing the strap for a normal boot |

**pre_power bindings** (`--phase pre-power`) are straps that must be in place
before the board gets power. Every power-on (`power on`, `power cycle`,
`power-all on`, the reboot after `sdwire flash`/`update`, `boot-test`, MCP and
REST) first checks those relays on the board and on every board sharing its
outlet. If a relay can't be reached, nothing is switched. labctl then drives
each relay to its desired state and only then applies power. If a strap fails
after a cycle's power-off, the boards are left off rather than booting
without it. There is no `--phase post-power` yet (bindings stored with it
by older versions are listed as inactive). When the
monitor daemon starts, it returns unheld relay channels to their default
state and leaves asserted bindings alone.

### Multi-Client Access

Use `labctl proxy start <sbc>` when several people need to watch the same
console. The proxy keeps viewers attached across normal SBC restarts and is
view-only unless you opt in with `--allow-write`. While a proxy is active,
`labctl connect` and `labctl console` refuse direct access for that SBC so
people do not silently bypass the shared session.

| Command | Description |
|---------|-------------|
| `labctl proxy start <sbc>` | Start a shared serial-console proxy for one SBC; reconnects across SBC restarts and is read-only by default (`--allow-write` to enable input, `--exit-on-disconnect` to stop instead) |
| `labctl proxy list` | Explain the current shared-console proxy mode |
| `labctl sessions <sbc>` | Show shared-console clients once proxy daemon mode exists |

### Health Monitoring

| Command | Description |
|---------|-------------|
| `labctl health-check` | Run all health checks |
| `labctl health-check --type ping` | Ping check only |
| `labctl health-check --sbc <name>` | Check single SBC |
| `labctl monitor` | Run the monitoring daemon in the foreground (`-i` interval, `--no-alerts`); it also samples power from metering outlets (`--no-power-sampling` turns that off) |
| `labctl services status` | Show the state of `labctl-monitor`, `labctl-mcp`, `labctl-web` and `ser2net` (exit 1 if any is not running) |

### User Management

| Command | Description |
|---------|-------------|
| `labctl user hash-password` | Generate password hash for config |
| `labctl user generate-key` | Generate random API key |
| `labctl user add <username>` | Interactive user creation with YAML output |
| `labctl user verify <username>` | Verify password against config |

### MCP Server (AI Integration)

| Command | Description |
|---------|-------------|
| `labctl mcp` | Start MCP server (stdio transport) |
| `labctl mcp --http 8080` | Start MCP server (HTTP transport, binds 127.0.0.1) |
| `labctl mcp --http 8080 --host 0.0.0.0` | Listen on other interfaces (requires `auth.enabled` with API keys) |
| `labctl mcp --http 8080 --cert C --key K` | HTTP transport over TLS |
| `labctl mcp [--http 8080 ...] --check` | Run the startup checks and exit: whether clients need API keys, or why the server would refuse to start |
| `labctl mcp ps [--json]` | List the running MCP servers: PID, start time, transport, whether each runs the installed build, and the claims it holds |
| `labctl mcp ps --stop-stale [--yes]` | Stop your own stdio servers left on an old build after an update |

### Shell Completion

```bash
eval "$(labctl completion bash)"   # or zsh; fish: labctl completion fish > ~/.config/fish/completions/labctl.fish
```

### Aliases

For convenience, common aliases are supported:
- `ls` → `list`
- `rm`, `delete` → `remove`
- `show` → `info`
- `on` → `power on`
- `off` → `power off`

## Configuration

Default config location: `~/.config/labctl/config.yaml`

System installs use `/etc/labctl/config.yaml`. That file contains credentials and
is intended to be group-readable by the `labctl` group, not world-readable. Any
user who should run `labctl` against the shared lab inventory must be added to
the `labctl` group and start a new login session afterward.

```yaml
serial:
  dev_dir: /dev/lab          # udev symlink directory
  base_tcp_port: 4000        # lowest auto-assigned ser2net TCP port
  default_baud: 115200

ser2net:
  config_file: /etc/ser2net.yaml
  enabled: true

# Authentication (disabled by default)
auth:
  enabled: false
  secret_key: "generate-a-random-string"
  session_lifetime_minutes: 480
  users:
    - username: admin
      password_hash: "generate with: labctl user hash-password"
      api_key: "generate with: labctl user generate-key"

# HTTPS (disabled by default)
web:
  cert_file: "/etc/labctl/ssl/cert.pem"
  key_file: "/etc/labctl/ssl/key.pem"

# TP-Link Kasa credentials (for KLAP-authenticated devices)
kasa:
  username: "your-tplink-email@example.com"
  password: "your-tplink-password"

database_path: ~/.config/labctl/labctl.db
log_level: WARNING

# SQLite tuning. WAL journal mode is always on; this controls how long
# a transaction will wait for an exclusive lock before giving up.
database:
  timeout_seconds: 10.0

# Power measurement: the monitor daemon reads every metering plug outlet
# and keeps the samples (see Power Control)
power_sampling:
  enabled: true
  sample_interval_seconds: 5.0   # each metering outlet, always
  watch_hz: 3.0                  # a watched outlet (power watch / measure)
  strip_queries_per_second: 4.0  # one strip's budget, all outlets together
  retention_days: 7              # samples kept; 0 keeps all of them
  max_watch_minutes: 120
```

> **Note on backups:** WAL mode creates `-wal` and `-shm` sidecar files
> next to `labctl.db`. Backup scripts should copy all three together,
> or quiesce the daemon and run `sqlite3 labctl.db 'PRAGMA wal_checkpoint(TRUNCATE)'`
> before copying just the main file.

## Web Interface

Start the web server:

```bash
labctl web --port 5000
```

Access at `http://localhost:5000`

Features:
- Dashboard with SBC status overview, including each board's latest
  watts at the wall (from the stored readings, refreshed every 5 s)
- Power control buttons
- Web-based serial console (xterm.js)
- Live `/activity` page backed by Server-Sent Events
- Claim badges on the dashboard and SBC detail pages; changes to a board
  someone else has claimed are refused (operators may override, logged)
- Custody on the dashboard (#87): each board card shows "Not functional"
  when its last release statement said it is not functional, "No
  statement" when its last claim ended without one (expired, session lost
  or force-released; both can show), and "Ack needed to claim" when
  claiming it requires an acknowledgement. The SBC detail page has a custody table: a row for
  each holder within the history labctl keeps (newest first, five shown
  and the rest behind "Show earlier holders") with who held it, the
  window, how the claim ended, what it said and how many changes it
  declared, and under it an expandable row with the release statement,
  the declared changes, the fingerprint and the state recorded at
  release; the actions labctl recorded outside claims are thin rows
  between holders. On a phone each holder is a stacked block with a
  label per field. It is the same data as `labctl custody <sbc> --json`
  (and the REST custody route). Like every custody
  view, it shows only activity recorded through labctl
- Settings and configuration view
- Optional login authentication (enable `auth.enabled` in config)
- Optional HTTPS with SSL/TLS certificates

### Enabling HTTPS

labctl supports native HTTPS via SSL/TLS certificates. This is recommended when
authentication is enabled, to protect credentials in transit.

**1. Generate a self-signed certificate:**

```bash
sudo mkdir -p /etc/labctl/ssl
sudo openssl req -x509 -newkey rsa:4096 -nodes \
  -keyout /etc/labctl/ssl/key.pem \
  -out /etc/labctl/ssl/cert.pem \
  -days 365 \
  -subj "/CN=labctl"
```

To include additional hostnames or IPs (recommended for avoiding browser warnings
on your local network):

```bash
sudo openssl req -x509 -newkey rsa:4096 -nodes \
  -keyout /etc/labctl/ssl/key.pem \
  -out /etc/labctl/ssl/cert.pem \
  -days 365 \
  -subj "/CN=labctl" \
  -addext "subjectAltName=DNS:labctl,DNS:tarrasque,DNS:tarrasque.local,IP:192.168.1.100"
```

**2a. Use via CLI flags (ad-hoc):**

```bash
labctl web --cert /etc/labctl/ssl/cert.pem --key /etc/labctl/ssl/key.pem
```

**2b. Or configure in config.yaml (persistent, recommended for systemd):**

```yaml
web:
  cert_file: "/etc/labctl/ssl/cert.pem"
  key_file: "/etc/labctl/ssl/key.pem"
```

**3. Set permissions for the systemd service:**

```bash
sudo chown root:labctl /etc/labctl/ssl/key.pem
sudo chmod 640 /etc/labctl/ssl/key.pem
sudo systemctl restart labctl-web
```

Access at `https://localhost:5000`. Your browser will warn about the self-signed
certificate — this is expected for lab use.

## REST API

Base URL: `http://localhost:5000/api` (or `https://` when SSL is configured)

When authentication is enabled, API requests require an `X-API-Key` header:

```bash
curl -H "X-API-Key: your-api-key" https://localhost:5000/api/sbcs
```

For self-signed certificates, use `curl -k` or `--cacert cert.pem` to bypass
certificate verification:

```bash
curl -k -H "X-API-Key: your-api-key" https://localhost:5000/api/sbcs
```

Key activity and claims endpoints:

| Endpoint | Description |
|----------|-------------|
| `GET /api/activity` | Query recent activity events with `limit`, `actor`, `source`, `sbc`, `result`, `since`, and `after_id` filters |
| `GET /api/claims` | List all active claims |
| `GET /api/claims/<sbc>` | Show the current claim on one SBC |
| `GET /api/claims/<sbc>/history` | Show released claim history for one SBC |
| `GET /api/claims/<sbc>/custody` | Custody record since a holder's last release (`custody_id`, default the caller; `since`) |
| `POST /api/claims/<sbc>` | Create a claim (`duration_minutes`, `reason`, `agent_name`; with `claims.require_agent_name` and auth off, `agent_name` is required; optional `custody_id`; `acknowledge_nonfunctional`, a boolean, needed on a board with `custody_ack_required` after a `functional: no` release, else 409 `nonfunctional_unacknowledged`). The response includes `custody` |
| `POST /api/claims/<sbc>/changes` | Declare a change on a board you hold (`category`, `description`, optional `revert_hint`); 201 with the stored change |
| `POST /api/claims/<sbc>/renew` | Renew a claim held by the current caller |
| `POST /api/claims/<sbc>/release` | Release a claim held by the current caller (optional `summary`, `functional_state`, `functional`, `fingerprint`) |
| `POST /api/claims/<sbc>/force-release` | Operator override for an active claim |
| `POST /api/claims/<sbc>/request-release` | Record a polite release request for the current claimant |

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/sbcs` | GET | List all SBCs |
| `/sbcs/<name>` | GET | Get SBC details |
| `/sbcs` | POST | Create SBC |
| `/sbcs/<name>` | PUT | Update SBC |
| `/sbcs/<name>` | DELETE | Remove SBC |
| `/sbcs/<name>/power` | GET | Get power state |
| `/sbcs/<name>/power` | POST | Control power (see below) |
| `/sbcs/<name>/power/reading` | GET | Power reading at the plug outlet (as MCP `power_read`; `code`: `sbc_not_found` 404, `no_power_plug` 400, `not_metering` 409, `read_failed` 502, `missing_extra` and `internal_error` 500) |
| `/sbcs/<name>/power/samples` | GET | Power over a window from the stored readings (as MCP `power_samples`). Query: `since` (required), `until`, `include_samples`, `max_samples`; `code`: `sbc_not_found` 404, `no_power_plug` and `invalid_window` 400, `not_metering` 409, `no_poller` 503 |
| `/sbcs/<name>/power/watch` | POST | Read the outlet about 3 times a second for a while (as MCP `power_watch`). Body: `{"minutes": N}` (default 10; 0 stops your own watches: with auth off every REST caller is the same `api:anonymous`, so it stops theirs too) |
| `/power/latest` | GET | Every plugged board's latest stored reading (`watts` is null without one in the last three baseline intervals); reads the database only |
| `/sbcs/<name>/ports` | POST | Assign a serial port |
| `/sbcs/<name>/console/info` | GET | Console connection info (TCP port, baud rate, and the proxy *settings* from config: `port_base`, write policy, client limit; not a running proxy's port) |
| `/sbcs/<name>/history` | GET | Status history |
| `/sbcs/<name>/uptime` | GET | Uptime statistics |
| `/ports` | GET | List all serial port assignments |
| `/status` | GET | Status overview of all SBCs |
| `/health/check` | GET, POST | Run a health check now (both methods; nothing is cached): pings, opens console ports and queries plugs |
| `/health` | GET | Service liveness and version (always open, no auth required) |

`POST /sbcs/<name>/power` takes `{"action": "on"|"off"|"cycle"}`, plus an
optional `delay` for a cycle (seconds, 0–86400; the default and the
minimum are the largest stored cycle delay among the boards on the plug
outlet, a board without one counting as 3.0),
`"no_wait": true` with a `"reason"` (required) for `on` to skip the rest
of the outlet's cycle delay since its last power-off, and
`"override_claim": true` to act on a board another user has claimed.
Power-on and cycle set the pre_power relays first
(see [Relays, Bindings and Recovery](#relays-bindings-and-recovery)). Responses:

| Status | Meaning |
|--------|---------|
| 200 | Done; the body includes the new `state` (and `delay_seconds` for a cycle; `wait_seconds` for `on`) |
| 400 | Bad `action` or `delay`, `no_wait` without a `reason` (or with another action), an out-of-range stored cycle delay, or no plug assigned |
| 403 | An `agent`-role user tried `override_claim` (`not_operator`) |
| 404 | No such SBC |
| 409 | Refused with nothing switched: the board is claimed (`sbc_claimed`) or must be claimed first (`claim_required`), `on`/`off` while a cycle of the board's outlet is running, or a pre_power relay couldn't be checked or set before power-on (`{"error": ..., "switched": false}`) |
| 429 | A cycle requested while another cycle of the same outlet is running, or within 5 s of the outlet's last one |
| 500 | The plug failed, or a strap failed after a cycle's power-off (the board may be off) |

See [docs/OPERATIONS.md](https://github.com/johnjezl/Embedded-Lab-Control/blob/main/docs/OPERATIONS.md) for the full claim and REST
error codes.

## MCP Server (AI Integration)

labctl includes an MCP (Model Context Protocol) server for AI assistant integration.
This allows tools like Claude Desktop and Claude Code to manage lab resources directly.

Install the MCP dependency from a checkout (the `[mcp]` extra):

```bash
pip install -e ".[mcp]"
# or from PyPI: pip install 'embedded-lab-control[mcp]'
```

**Resources** (read-only data): `lab://sbcs`, `lab://sbcs/{name}`, `lab://power/{name}`,
`lab://serial-devices`, `lab://sdwire-devices`, `lab://ports`, `lab://health/{name}`,
`lab://status`, `lab://claims`, `lab://claims/{name}`, `lab://claims/history/{name}`,
`lab://claims/metrics`, `lab://activity/recent`, `lab://activity/{name}`

**Tools** (actions): `power_on`, `power_off`, `power_cycle`, `power_read`,
`power_samples`, `power_watch`, `run_health_check`,
`add_sbc`, `remove_sbc`, `update_sbc`, `assign_serial_port`, `assign_power_plug`,
`set_network_address`, `sdwire_to_dut`, `sdwire_to_host`, `sdwire_update`,
`flash_image`, `serial_capture`, `serial_capture_start`, `serial_send`, `boot_test`, `boot_test_status`, `list_images`,
`delete_image` (and more: see the docs)

**Uploads**: clients upload builds over HTTP to the MCP server
(`PUT /images/<name>`, same API key) and pass the bare name to
`flash_image`, `sdwire_update` or `boot_test`, so an agent can build on
another machine ([Uploading images](https://github.com/johnjezl/Embedded-Lab-Control/blob/main/docs/MCP_SERVER.md#uploading-images)).

**Prompts**: `debug_sbc` (guided SBC debugging), `lab_report` (comprehensive status)

See `docs/MCP_SERVER.md` for full tool parameters and usage.

**Safety:** destructive tools (power off, flashing, `serial_send`, deletions,
…) act only when called a second time with a confirmation token; host files
are reachable only under directories you allowlist in `mcp.allowed_*_paths`
(none by default); the HTTP transport binds loopback and requires the web
users' API keys (`Authorization: Bearer`) when `auth.enabled` is set. See
[Security Considerations](https://github.com/johnjezl/Embedded-Lab-Control/blob/main/docs/MCP_SERVER.md#security-considerations).

### Claude Desktop / Claude Code Configuration

For several Claude Code agents sharing the lab (each with its own API key,
so claims keep them apart), see
[Connecting Claude Code agents](https://github.com/johnjezl/Embedded-Lab-Control/blob/main/docs/CLAUDE_CODE_AGENTS.md).

For a single local client over stdio, add to your MCP client configuration
(reading `/etc/labctl/config.yaml` requires the `labctl` group; otherwise
point `-c` at your own config):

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

### Claude Code skill: /deploy-and-test

labctl ships a Claude Code skill, `/deploy-and-test`, that builds, deploys
over SDWire, power-cycles and checks the serial console using the labctl
MCP tools. Install it where Claude Code loads skills (it picks it up in its
next session):

| Command | Description |
|---------|-------------|
| `labctl skill install [-p DIR]` | Install for one project: `DIR/.claude/skills/deploy-and-test/SKILL.md` (default: the current directory) |
| `labctl skill install --user` | Install for all your projects: `~/.claude/skills/deploy-and-test/SKILL.md` |
| `labctl skill install --with-config` | Also write an example `.claude/deploy-config.json` (only if there is none) |
| `labctl skill install --force` | Also replace labctl's copy when it was edited by hand, or is newer than this labctl's (an unedited older version with the marker line is updated without it; one from 0.3.0 or earlier needs it) |
| `labctl skill list [-p DIR]` | Show each bundled skill: current, older version (with `(before the marker)` for 0.3.0 or earlier), newer version, edited, not labctl's, or not installed, in the project and for the user |
| `labctl skill uninstall [-p DIR \| --user] [--force]` | Remove it (`--force` for an edited copy; only labctl's own skills) |

The skill expects a connected labctl MCP server in the project, and reads
per-board settings from `.claude/deploy-config.json` (`install` says where
and shows the format). After upgrading labctl, re-run `labctl skill install`
to update an older copy.

labctl only replaces or removes its own copy, which carries a
`<!-- labctl-bundled-skill: ... -->` marker line (or is an unedited version
from before the marker). A project's own skill under the same name, such as
its own `deploy-and-test`, is never touched, even with `--force`: `install`
refuses and `list` shows `not labctl's` (#106). To adapt labctl's skill into
the project's own, delete the marker line.

A copy from labctl 0.3.0 or earlier (before the marker), or one copied from
the repository by hand before `labctl skill install` existed, counts as
labctl's only while it is unedited (line endings aside), and is replaced or
removed only with `--force`: nothing in it says labctl installed it, and a
project may have adopted it as its own. If you edited one, labctl can't
tell it from a project's own skill: move it aside or delete it, then run
`labctl skill install`.

## Systemd Services

Install labctl system-wide with systemd services:

```bash
sudo ./scripts/install-services.sh

# Optional: MCP server over HTTP on 127.0.0.1:8080
sudo systemctl enable --now labctl-mcp
```

`install-services.sh` creates the `labctl` user and group and installs
labctl with the `web,mcp,kasa,sdwire` extras into `/opt/labctl/venv`, linked as
`/usr/local/bin/labctl`. It sets up `/etc/labctl/config.yaml` (root:labctl,
640) and `/var/lib/labctl`, and makes the udev rules file,
`/etc/ser2net.yaml` and the services' database writable by the `labctl`
group. A new config puts the database in `/var/lib/labctl/db` (setgid
2775, the file 664); if `database_path` names another file, the script
leaves it alone and prints how to move it there. It writes
`/etc/sudoers.d/labctl` for `udevadm` and `systemctl restart ser2net`.
It enables and starts `labctl-web` and `labctl-monitor`; `labctl-mcp` is
installed but not enabled. For USB relays, also install the `actuators` extra
into the venv (`sudo /opt/labctl/venv/bin/pip install "<checkout>[actuators]"`).

`labctl-mcp` runs `labctl mcp --http 8080`, which binds 127.0.0.1. To
reach it from other machines, enable `auth.enabled` with API keys and
override the command in a drop-in (`sudo systemctl edit labctl-mcp`). The
drop-in must clear `ExecStart` before setting it again:

```ini
[Service]
ExecStart=
ExecStart=/opt/labctl/venv/bin/labctl -c /etc/labctl/config.yaml mcp --http 8080 --host 0.0.0.0
```

To update an existing install after `git pull` (keeps config and database):

```bash
sudo ./scripts/update.sh
```

When the configured database is `/var/lib/labctl/db/labctl.db` (also when
written through a symlinked `/var/lib/labctl`), both scripts keep it (and
its directory) writable by the `labctl` group, and make sure group members
can traverse `/var/lib/labctl`: they add group search (`g+x`) when it
belongs to the `labctl` group, and warn when members still can't reach it
(e.g. it belongs to another group). Otherwise they print a note and leave
the database alone.

### Moving the database

Installs from before the `/var/lib/labctl/db` directory keep the database
elsewhere (e.g. `/var/lib/labctl/labctl.db` or
`/var/lib/labctl/.config/labctl/labctl.db`), which only the `labctl` user
can write. To let `labctl` group members write it from the CLI, move it:

Every step runs as root: your own account may not be able to see into
`/var/lib/labctl` at all.

```bash
sudo systemctl stop labctl-web labctl-monitor labctl-mcp
OLD=/var/lib/labctl/labctl.db          # your current database_path (named labctl.db)
sudo install -d -o labctl -g labctl -m 2775 /var/lib/labctl/db
# A clean stop normally leaves no -wal/-shm; move them too if present.
sudo sh -c 'for f in "$1" "$1-wal" "$1-shm"; do
    if [ -e "$f" ]; then mv -v "$f" /var/lib/labctl/db/; fi
done' sh "$OLD"
# Check the database arrived before going on: if it isn't there,
# update.sh creates a new, EMPTY database at the new path.
sudo ls -l /var/lib/labctl/db/labctl.db
# Set database_path: /var/lib/labctl/db/labctl.db, then copy the config to
# the service copy (update.sh refuses to run while the two differ):
sudoedit /etc/labctl/config.yaml
sudo -u labctl cp /etc/labctl/config.yaml /var/lib/labctl/.config/labctl/config.yaml
sudo ./scripts/update.sh   # or install-services.sh: sets 2775/664, restarts
sudo systemctl start labctl-web labctl-monitor   # and labctl-mcp if you use it
```

`update.sh` restarts the enabled services itself; the last line covers any
you started by hand. As a group member, a write such as
`labctl claim <sbc> -r test` then `labctl release <sbc>` should now work
without `sudo -u labctl`.

## Getting Help

- **Questions, ideas, and lab setups**: [GitHub Discussions](https://github.com/johnjezl/Embedded-Lab-Control/discussions).
  Ask there for setup help, "how do I ...", hardware you'd like supported,
  or anything you're not sure is a bug.
- **Bugs**: [open an issue](https://github.com/johnjezl/Embedded-Lab-Control/issues/new/choose)
  with your labctl version (`labctl --version`), how you installed it, and
  steps to reproduce.
- **Security problems**: don't open a public issue; see the
  [Security Policy](https://github.com/johnjezl/Embedded-Lab-Control/blob/main/SECURITY.md).

## Development

```bash
# Run tests (in parallel, one worker per CPU; drop -n auto to run them
# in one process). Their temporary files go to /dev/shm when it's
# writable; set TMPDIR (or pass --basetemp) to put them elsewhere.
pytest tests/ -n auto

# Format code
black src/ tests/
isort src/ tests/

# Lint
flake8 src/ tests/
```

## Documentation

- [Implementation Plan](https://github.com/johnjezl/Embedded-Lab-Control/blob/main/docs/IMPLEMENTATION.md) - Development roadmap and status
- [Mapping USB Serial Adapters](https://github.com/johnjezl/Embedded-Lab-Control/blob/main/docs/HARDWARE_MAP.md) - Stable `/dev/lab` names from USB paths
- [Decision Log](https://github.com/johnjezl/Embedded-Lab-Control/blob/main/docs/DECISIONS.md) - Architecture decisions
- [MCP Server](https://github.com/johnjezl/Embedded-Lab-Control/blob/main/docs/MCP_SERVER.md) - AI integration, security model
- [Claude Code Agents](https://github.com/johnjezl/Embedded-Lab-Control/blob/main/docs/CLAUDE_CODE_AGENTS.md) - One API key per agent, setup and launch
- [Operations](https://github.com/johnjezl/Embedded-Lab-Control/blob/main/docs/OPERATIONS.md) - What every command and tool changes
- [Security Policy](https://github.com/johnjezl/Embedded-Lab-Control/blob/main/SECURITY.md) - Reporting vulnerabilities
- [Releasing](https://github.com/johnjezl/Embedded-Lab-Control/blob/main/docs/RELEASING.md) - Publishing a version to PyPI

## License

MIT
