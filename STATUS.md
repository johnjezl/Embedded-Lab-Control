# Project Status

## Current State

- **Milestone**: Public PyPI release (`embedded-lab-control`)
- **Sub-task**: long hardware runs, designed together in a comment on
  #128, as PRs stacked in this order: #128 (`stop_on_failure`, PR #144),
  #134 (progress, idle timeouts, D028, PR #145), #133 (console capture to
  a file, D029, PR #146), #137 item 4 (background boot tests, D030; branch
  `feat/137-background-boot-test`).
  #141 (D027, schema v19, PR #142) merged 2026-12-22, not deployed. #138
  (D026, PR #140) merged 2026-12-21 and #137 items 1, 2 and 5 (PR #139)
  2026-12-20, not deployed. #98 and #101 (D025, PR #136) deployed
  2026-12-17
- **Status**: `main` has everything merged through PR #110 (power
  readings docs); #94 part 3 (PR #108: CLI, REST, dashboard watts) deployed
  2026-12-08 and the MCP tools checked live against it; 0.3.0 published.
  See `docs/IMPLEMENTATION.md`.
- **Open follow-ups**: #19 (remaining by-path root operations in the
  install/update scripts), #38 (BoardPower refactor: one board-level
  power operation with a structured result, and a lab-wide per-outlet
  lock); #48 coverage; #9 serial flow control.

## Last Session

- **Date**: 2026-12-25
- **Branch**: `fix/web-tls-handshake`, PR for review
- **Completed**: a client that stalls its TLS handshake no longer blocks
  the web server, and one that sends no request is dropped (D031). Found on the lab host, where a port scanner had
  hung the dashboard
- **Next**: review and merge (the user merges), then deploy

## Previous Session (long hardware runs)

- **Date**: 2026-12-22
- **Branch**: `feat/128-stop-on-failure` (#128), PR for review
- **Completed**:
  - The 30-minute interruption in #134 traced: Claude Code's idle limit on
    a silent tool call, not a labctl timeout
  - Joint design for #128, #133, #134 and #137 item 4, posted on #128
  - `boot_test` `stop_on_failure`, CLI `--stop-on-failure` (PR #144)
  - #134: progress for every MCP call, `claim_sbc` `idle_timeout_minutes`,
    `mcp.http_session_idle_minutes`, the timeouts documented
  - #133: one shared reader per console, `serial_capture_start/_stop/_status`,
    `boot_test` reads the console from power-on
  - #137 item 4: `boot_test(background=true)`, `boot_test_status`,
    `boot_test_stop`, `board_busy`, a narrower hardware lock
- **Next**: review and merge #144, #145, #146 and #137 item 4's PR in that
  order (the user merges); try them on a real board after deployment

## Previous Session (#141)

- **Date**: 2026-12-20
- **Branch**: `feat/141-power-on-wait` (#141), PR for review
- **Completed**:
  - Every power-on path waits out what is left of the outlet's cycle
    delay since its last power-off, and says how long (CLI, MCP, REST,
    web, `power-all on`, MCP `flash_image`); the activity stream records
    the wait, failed power-ons included
  - Every power-off path records the off per outlet (schema v19,
    `outlet_switches`), failed and unconfirmed ones too; a confirmed on
    clears it
  - Override: `--no-wait` (CLI, `--reason` optional), `no_wait` with a
    required `reason` (MCP, REST)
  - D027; docs in README, OPERATIONS, MCP_SERVER
- **Next**: review and merge (the user merges); deploy (schema v19: back
  up the DB, upgrade and restart every labctl service together). Open:
  whether `power-all on` should get `--no-wait`, and whether `power
  cycle` should get a way below the floor (both out of #141's scope)

## Previous Session (#137)

- **Date**: 2026-12-19
- **Branch**: `feat/138-stale-mcp-servers` (#138), PR for review
- **Completed**:
  - Servers notice a reinstall and say so in every tool result (D026)
  - `labctl mcp ps`, `--stop-stale`; `update.sh` reports old servers
- **Next**: review and merge (the user merges); deploy (no schema change);
  then reconnect every stdio session once: servers started before it have
  no build record

## Previous Session (#98, #101)

- **Date**: 2026-12-15
- **Branch**: `fix/98-101-custody-robustness` (#98, #101), merged (PR #136)
- **Completed**:
  - Assigning a board the SDWire it has keeps its card history
  - Custody counts activity rows with unreadable times instead of failing
  - A relay driver's close error after a good write is logged, not
    recorded as a failure
  - A claim renewed after an MCP HTTP restart is the caller's own (D025)
- **Next**: review and merge (the user merges); deploy (no schema change)

## Previous Session (#104)

- **Date**: 2026-12-15
- **Branch**: `fix/104-kasa-timeout` (#104), merged (PR #135)
- **Completed**:
  - Every Kasa attempt and call is bounded (8 s, 18 s), on a thread that
    can't hold the caller; a timed-out switch is read, not repeated, and
    reported as unknown unless it worked
  - One unresponsive outlet no longer stalls the poller's others
- **Next**: review and merge (the user merges); deploy (no schema change)

## Previous Session (#114-#116)

- **Date**: 2026-12-15
- **Branch**: `fix/114-116-strict-mcp-args` (#114, #115, #116), PR for review
- **Completed**:
  - Every MCP text argument is plain `str` (arrives as sent) and every
    MCP boolean is `StrictBool`; a test reads the registered tools and
    fails on any other type
  - Claim text with no UTF-8 form is refused (`invalid_claim_text`) on
    MCP, CLI and REST
- **Next**: review and merge (the user merges); deploy (no schema
  change). Clients sending string booleans or `null` texts are refused

## Previous Session (#71)

- **Date**: 2026-12-14
- **Branch**: `fix/71-flash-stop` (#71), PR for review
- **Completed**:
  - `labctl.sdwire.writer`: labctl feeds `sudo -n dd` through its own
    pipe and runs xz/gzip itself; a timeout (scaled to the image), a
    stall (90 s), an error or Ctrl-C closes dd's input and has sudo relay
    SIGTERM (never SIGKILL to sudo), within the #47 sudoers rule
  - "Confirmed stopped" = sudo reaped and no `dd of=<card>` in /proc;
    otherwise the error says the card may still be being written, a
    reaper takes over, the card is refused for switching, and the MCP/CLI
    keep the claim renewed until dd exits
  - No `sync` after dd; the update-files `sync` bounded; CLI
    `--timeout`/`--stall-timeout`, MCP `timeout`/`stall_timeout`
  - Tests with fake sudo/dd/xz/gzip/sync on PATH (never the real ones)
- **Next**: review and merge (the user merges); the manual check on a
  bad card is #126; deploy (no schema change).
  Follow-up idea: `mount` has no timeout yet

## Previous Session (#87)

- **Date**: 2026-12-13
- **Branch**: `feat/custody-timeline-87` (#87), PR #120 (ready for review)
- **Completed**:
  - Custody timeline on the SBC detail page, as a history table (a row
    per holder, details in an expandable row under it), from
    `get_custody(board_history=True, max_holders=50)`; `actions_by_period`
    in full blocks; badges from one batched `custody_status`; Phase 2's
    notice folded into a one-line alert; D019
  - Built by a builder agent and looped past a blind critic that seeded
    a scratch database, rendered the pages through pytest and compared
    screenshots at 1440 and 390 px with the established pages
- **Next**: review and merge PR #120 (the user merges); deploy (no
  schema change). Layout problems also on main are #119 (navbar and
  serial-ports table at 390 px, single-column dashboard at 1440 px)

## Previous Session (#86)

- **Date**: 2026-12-12
- **Branch**: `feat/custody-phase-2` (#86), PR for review
- **Completed**:
  - Schema v18: `custody_changes` (pruned with its claim) and
    `sbcs.custody_ack_required`, upgrade tested from a vendored v17
    schema with data
  - `record_change` on MCP / CLI / REST; declared changes under each
    holder in the custody block and `get_custody`; the agent guidance
    (MCP instructions, deploy-and-test skill, agents guide)
  - Per-SBC acknowledgement before claiming after a `functional: no`
    release (MCP, CLI, REST; web edit form and board page; no web
    claim flow, so no web acknowledgement step)
  - Owner's choice: `record_change`'s MCP text arguments are plain `str`
    (the SDK JSON-parses anything else); D018 decision 4
- **Next**: review and merge the PR; deploy (schema v18: back up the DB,
  restart every labctl service together, reconnect stdio MCP agents).
  Follow-ups to file: `release_sbc` text arguments hit the same SDK
  JSON pre-parse; claim text (`reason`, `agent_name`) with lone
  surrogates crashes `claim_sbc`; the timing-sensitive
  `test_web.py::TestPowerSamplingEndpoints::test_samples`

## Previous Session (#94 part 3)

- **Date**: 2026-12-09
- **Branch**: `feat/power-cli-94` (#94 part 3), PR #108 merged (6 review
  rounds; a signal-mask race seen only on CI's Python 3.13 fixed)
- **Completed**:
  - #94 part 2 deployed and checked live through MCP
  - #94 part 3: `labctl power samples` / `watch` / `measure`, REST
    samples / watch / latest, dashboard and board-page watts from the
    stored readings (`latest_power`), README accuracy notes, D017.13
- **Next**: close #94 and resume custody Phase 2 (#86). Watched outlets get ~2.4 readings/s against the
  2.9 the poller reports (baseline reads take the watched outlet's slot);
  worth a follow-up issue

## Previous Session (#94 part 2)

- **Date**: 2026-12-08
- **Branch**: `feat/power-samples-94` (#94 part 2), PR #107 merged
- **Completed**:
  - #94 part 2: the monitor daemon's power poller (`labctl.power.poller`),
    stored samples and window summaries (`labctl.power.samples`, schema
    v17), MCP `power_samples` and `power_watch`, `power_sampling` config
- **Next**: review and merge part 2; deploy (schema v17: back up the DB,
  restart every labctl service together); the 30-minute soak at the
  chosen rates; part 3 (CLI/REST sampling, dashboard)

## Previous Session (#94 part 1)

- **Date**: 2026-12-08
- **Branch**: `feat/power-readings-94` (#94 part 1), PR #102 merged
- **Completed**:
  - HS300 hardware test (2026-12-07, `scripts/power-meter-spike.py`):
    readings refresh about every 0.32 s, one request per outlet,
    ~6 requests/s per strip, a persistent session held 6 min at 3 Hz
    while another outlet was switched 7 times (results on #94)
  - #94 part 1: `PowerMeter` / `PowerReading` / `MeteringNotSupportedError`,
    Kasa `read_power`, MCP `power_read`, `labctl power read`,
    `GET /api/sbcs/<name>/power/reading`
- **Next**: review and merge part 1; part 2 (per-strip poller, SQLite
  readings, schema v17, `power_samples`); part 3 (CLI/REST sampling,
  dashboard); the 30-minute soak

## Previous Session (#85)

- **Date**: 2026-12-07
- **Branch**: `feat/custody-phase-1` (#85), PR open, not merged
- **Completed**:
  - #85: custody on claim (`custody` in `claim_sbc` / `labctl claim` /
    REST claim results), release statements (`summary`,
    `functional_state`, `functional`, `fingerprint`, plus the recorded
    `observed` state), `get_custody` / `labctl custody` /
    `GET /api/claims/<sbc>/custody`; schema v16 (custody columns,
    indexes, backfill); shared-hardware actions echoed to every sharing
    board; MCP server exit ends its claims as `session-lost` (HTTP
    SIGTERM keeps them). Built by two builders, each judged by blind
    critics, then a whole-diff integration review (D016)
- **Next**: review and merge the PR; deploy with #73/#76/#78 (schema
  v16: restart every labctl service together, back up the DB first,
  reconnect stdio MCP agents); then Phase 2 (#86)

## Previous Session (#78)

- **Date**: 2026-11-17, review rounds 5 to 8 on 2026-12-06
- **Branch**: `feat/sdwire-large-files-78` (#78), PR #79 open (eight
  review rounds fixed); review follow-ups filed as #80 (shared SD read
  round trip), #81 (CLI `--length` needs `--max-bytes`), #89 (switch
  OSErrors reported as `Read failed`), #90 (python-kasa 0.13 breaks
  the Kasa strip tests) and #91 (sdwire_hash holds the hardware lock)
- **Completed**:
  - #78: `sdwire_cat` `offset`/`length` (CLI `--offset`/`--length`);
    new `sdwire_hash` MCP tool and `labctl sdwire hash` (sha256, sha1,
    sha512, md5, crc32; whole file or a range, chunked on the host);
    `mcp.max_read_mb` (default 4 MiB) caps one `sdwire_cat` result (a
    larger `max_bytes` is lowered to it). Reading an 8 MiB file whole had
    dropped Claude Code's MCP connection (manual `/mcp` reconnect)
- **Next**: review, PR, merge; deploy with #73/#76

## Previous Session

- **Date**: 2026-11-08 to 2026-11-13
- **Branch**: #73 and #75 merged (PRs #74, #75); #76 in a PR
  from `fix/kasa-missing-zone-76`
- **Completed**:
  - #76: python-kasa before 0.11 (0.7.7 on Python 3.10) no longer fails
    a refresh when the device's time zone can't be loaded: labctl gives
    its IOT `Time` module the fallback 0.11+ has (device clock as UTC;
    labctl never reads it), applied when the module doesn't catch the
    error itself. A first version remembered the failure per device;
    review found the root cause could be fixed instead
  - #73: claims held for an MCP session (`claim_sbc(hold="session")`,
    schema v15 `claims.hold`, `claims.session_timeout_minutes`);
    `claim_status` / `claim_warnings` as a second content block in MCP
    tool results;
    `require_claim` refusals name the caller's lapsed claim; CLI, web,
    docs, `/deploy-and-test` skill updated (D015)
  - #75 (merged): the `kasa` extra installs `tzdata` on Python 3.10
    (GitHub's runners dropped the legacy `PST8PDT` zone and main's 3.10
    CI had gone red); a missing zone fails at once naming the install
    command. Follow-up #76
- **Next**: review and merge the #76 PR; deploy (schema v15), then reconnect stdio
  MCP agents and run `labctl skill install --force` in agent projects

## Previous Session (0.3.0)

- **Date**: 2026-11-02
- **Branch**: `release/0.3.0`
- **Completed**:
  - 0.3.0 prep: `__version__` 0.3.0; CHANGELOG `[Unreleased]` became
    `[0.3.0] - 2026-11-02` with a summary and upgrade notes (schema v14,
    reconnect stdio MCP agents, `Z` timestamps in REST), duplicate
    Added/Fixed headings merged, link definitions updated
- **Next**: merge, tag `v0.3.0` on main, check TestPyPI, approve the
  `pypi` deployment (user)

## Previous Session (0.2.x)

- **Date**: 2026-10-31
- **Branch**: `main` (PR work in worktrees)
- **Completed**:
  - #42, #43: #41 safety and config fixes (deployed 2026-10-30)
  - #44: long calls keep the caller's claim alive (#2; deployed
    2026-10-30)
  - #45: P2 release prep (lab-specific files removed, generic adapter
    guide, sdist with tests/config/docs, one-line missing-extra errors,
    PyPI install docs, CI triggers)
  - #46: release workflow (trusted publishing), version 0.2.0, CHANGELOG
    release section, `docs/RELEASING.md`
  - Issues #47-#52 filed from the Phase 0 scratch list
  - 0.2.0 tagged and published to PyPI, TestPyPI and GitHub Releases;
    clean install from PyPI checked
  - #53: README Features list covers SDWire, relays, boot testing, MCP
  - 0.2.1 prep: version and CHANGELOG section
  - #51: `labctl services status` asks systemctl for UTC times
  - #49: tests refuse non-loopback network access; fake clock and no
    settle sleeps (full run ~15 → ~11 min)
- **Next**: tag `v0.2.1` on main and approve the `pypi` deployment (user)

## Earlier Session (Activity Stream)

- **Date**: 2026-04-20
- **Branch**: current working tree
- **Completed so far**:
  - Activity stream Phase A: `audit.emit()`, contextvars, schema v5, CLI query command
  - Activity stream Phase B: SSE broadcaster, `/activity` page, `/activity/stream`, `/api/activity`, CLI `--follow`
  - Activity stream Phase C: MCP mutating tools now run under audit context (`source=mcp`)
  - Activity stream Phase C: Flask request lifecycle now sets audit actor/source for API and web mutations
  - Regression tests added for MCP, API-key, and logged-in web attribution
  - Activity stream Phase D: `lab://activity/recent` and `lab://activity/{sbc_name}` MCP resources
  - Activity stream Phase D: `labctl activity export --format ndjson`
  - Activity stream Phase D: 30-day activity retention sweep wired into the existing claim-sweep loop
  - Config-path fixes for shared `/etc/labctl/config.yaml`, including `~` expansion and unreadable-path handling
  - Installer/update scripts now preserve existing config contents and repair shared-config permissions
- **Pending**:
  - Activity stream follow-up polish: newest-first ordering cleanup
  - Activity stream follow-up polish: timezone-aware timestamp rendering

## Previous Session

- **Date**: 2026-03-28
- **Completed**:
  - MCP (Model Context Protocol) server for AI assistant integration
  - Two-tier serial device management (serial_devices table, CLI commands, udev generation)
  - Kasa Smart Power Strip support (auto-detect, multi-outlet, KLAP auth, retry logic)
  - Native HTTPS for web server (--cert/--key flags, web: config section)
  - SBC rename support (CLI, API, web UI)
  - CLI logging initialization (basicConfig, -v/-q flags)
  - Fixed health check power probe, monitor ping under systemd, Kasa session cleanup
  - Default log level changed to WARNING, Kasa logging lowered to DEBUG
  - Kasa debug script (scripts/kasa-debug.py)
  - Sudoers/permissions setup for udev and ser2net without sudo

## Blockers

- On Python 3.10, Kasa devices on KLAP login version 2 (e.g. TP-Link HS300
  HW v2.0 firmware 1.1.2) can't be controlled: python-kasa 0.12, the first
  release that handles them, needs Python 3.11+, and 3.10 gets 0.7.7.
  Python 3.11+ installs are fixed (the failures, intermittent at first and
  total from Sep 2026, were python-kasa using KLAP v1 for these devices).
  Upstream: python-kasa #1604, #1648, PR #1731.

## Notes

- **All Milestones Complete!** (M1–M7 plus the features below)
- 2038 tests collected (2026-10-29); CI runs Python 3.10–3.13
- Database schema v19 (v8: actuators/bindings, v9: claim owners,
  v10/v11: uploaded images, v12: status history index, v13: activity
  agent name, v14: claim and activity times converted to UTC, v15: claim
  hold for session claims, v16: custody columns and release statements,
  v17: power samples, watches and the poller heartbeat, v18: declared
  changes (custody_changes) and the per-board acknowledgement setting,
  v19: when each plug outlet was last switched off and on)
- Schema migration is automatic and preserves existing data
- Two config files may need to be kept in sync (user + labctl system user)
  - Recommendation: use /etc/labctl/config.yaml as single source of truth
- HTTPS uses Flask's built-in server (suitable for lab use, not for the
  internet), with the TLS handshake off its accept loop (D031)
- Monitor service needs AmbientCapabilities=CAP_NET_RAW for ping to work
- MCP server available via `labctl mcp` (stdio) or `labctl mcp --http <port> [--host <addr>]`

## Milestones Summary

| Milestone | Description | Status |
|-----------|-------------|--------|
| M1 | Foundation (udev, ser2net, CLI) | Complete |
| M2 | Data Layer (database, manager) | Complete |
| M3 | Power Control (Tasmota/Shelly/Kasa) | Complete |
| M4 | CLI Completion | Complete |
| M5 | Web Interface (Flask, REST API) | Complete |
| M6 | Multi-Client Serial | Complete |
| M7 | Monitoring and Health | Complete |
| - | Deferred Items | Complete |
| - | Authentication | Complete |
| - | MCP Server | Complete |
| - | SDWire Support | Complete |
| - | Hardware Claims (PR #1; enforcement PRs #22/#24/#25) | Complete |
| - | Activity Stream | Complete |
| - | Actuators / Bindings (PR #4; all power paths PR #37) | Complete |
| P0 | PyPI release: installable + mcp 2.x SDK (PR #12) | Complete |
| P1 | PyPI release: safety (PRs #13–#18, #22–#26) | Complete, deployed |
| P2 | PyPI release: publish | Next |
