# Embedded Lab Control (labctl)

## Project Overview
Centralized management system for embedded development lab resources. Provides deterministic USB serial access, power control, resource tracking, health monitoring, and AI integration for multiple SBCs.

## Key Documentation
- `docs/IMPLEMENTATION.md` - Milestone TODOs (update status here!)
- `docs/AGENT_RULES.md` - **READ THIS FIRST** - Development process rules
- `docs/DECISIONS.md` - Design decision log
- `docs/MCP_SERVER.md` - MCP server architecture and usage
- `STATUS.md` - Current project state
- `CHANGELOG.md` - Track all changes

## Development Rules (Summary)
1. Read `docs/AGENT_RULES.md` before starting any work
   - **Production safety (AGENT_RULES 1.2):** this host runs the live lab; outside pytest, run labctl code only in a scratch environment (`s="$(scripts/dev-scratch.sh)" && eval "$s" && labctl ...`, in that form), and copy the rule word for word into every sub-agent brief
2. Follow the TODO list in `docs/IMPLEMENTATION.md`
3. Update TODO icons: ☐ → ✅ when complete, ⏸️ if deferred
4. Write tests for all code
5. Work on a feature branch: commit and push freely, open a PR, and leave merging to the user
6. Update `CHANGELOG.md` after each sub-milestone
7. Update `STATUS.md` at session start/end
8. The web UI pages are frozen (D021, AGENT_RULES 1.5): fixes only; new features ship on the CLI and MCP, plus a REST endpoint where it helps automation. The REST API stays open

## Current State
All milestones (M1-M7) complete; the PyPI release (P2 publish) is done (the SDWire sudoers rule stays manual; the install/update scripts check for it, #47): 0.2.x is published as `embedded-lab-control` (0.3.0 in preparation) (releases: `docs/RELEASING.md`). Additional features: authentication (session-based web + API key), MCP server (stdio or HTTP with API-key auth and TLS, two-step confirmation for destructive tools, host path allowlist, image uploads), hardware claims enforced on every surface (fixed or held for the MCP session, #73), device custody (what happened to a board since your last claim, release statements, declared changes via `record_change`; informative unless a board opts in to an acknowledgement after a `functional: no` release; #85, #86, D016, D018), activity stream, serial device management, Kasa power strip support, power readings from metering plug outlets (the monitor daemon samples them; energy over a window, watches at ~3 Hz, `labctl power measure`, dashboard watts; #94, D017), SDWire, USB relay actuators with per-board bindings (`pre_power` straps applied on every power-on path), a power-on waits out the outlet's cycle delay since its last power-off (#141, D027; `no_wait` needs a reason over MCP and REST), HTTPS.

## Tech Stack
- Python 3.10+
- Click (CLI)
- Flask (web/API)
- SQLite (database, schema v20)
- ser2net (serial over TCP)
- MCP SDK (AI integration via Model Context Protocol)
- python-kasa (TP-Link Kasa smart plug/strip control)
- sdwire (SD card multiplexer control — SDWire/SDWireC/SDWire3)
- pyserial (USB relay actuators — LCUS-1 driver)
- pytest (testing)

## Commands Reference
```bash
# Run tests (in parallel, one worker per CPU; about 2 min)
pytest tests/ -n auto

# Run specific test file
pytest tests/unit/test_mcp_server.py -v

# Format code
black src/ tests/
isort src/ tests/

# Lint
flake8 src/ tests/

# Install with all extras
pip install -e ".[dev,web,mcp,kasa,sdwire,actuators]"

# Scratch environment for running labctl outside pytest (AGENT_RULES 1.2):
# scratch config + database, free ports in 20000-32767, no fallback to /etc/labctl;
# always in this form, which checks the script's exit status (a missing or
# failed script then stops labctl; a bare `eval "$(...)"` of nothing succeeds)
s="$(scripts/dev-scratch.sh)" && eval "$s" && labctl list   # or dev-scratch.sh DIR
s="$(scripts/dev-scratch.sh "$DIR")" && eval "$s" && labctl web --port "$LABCTL_SCRATCH_WEB_PORT"
```

## Key Architecture
- `src/labctl/core/` - Config, database, models, resource manager
- `src/labctl/cli.py` - Click CLI (all commands)
- `src/labctl/web/` - Flask web UI and REST API
- `src/labctl/power/` - Power controllers (Tasmota, Kasa, Shelly), power metering (`metering.py`), the sampling poller (`poller.py`) and stored readings (`samples.py`: windows, watches, latest watts)
- `src/labctl/health/` - Health checks, monitoring daemon (also runs the power poller), alerts
- `src/labctl/serial/` - ser2net config, serial proxy, udev rules
- `src/labctl/sdwire/` - SDWire SD card multiplexer control
- `src/labctl/actuators/` - USB relay drivers (LCUS-1, mock) and binding runtime (pre_power straps, recovery composites)
- `src/labctl/services.py` - systemd service checks (`labctl services`)
- `src/labctl/mcp_server.py` - MCP server (resources, tools, prompts)
- `src/labctl/build_id.py`, `src/labctl/mcp_processes.py` - which build is installed and loaded, and the running MCP servers (`labctl mcp ps`, #138)
