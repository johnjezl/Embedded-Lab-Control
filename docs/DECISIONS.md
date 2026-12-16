# Decision Log

This document records significant design decisions made during development.

---

## D001: Use physical USB path for udev rules

- **Date**: 2024-12-31
- **Context**: Need deterministic device naming for USB-TTL adapters
- **Options Considered**:
  1. USB device serial number
  2. Physical USB port path (KERNELS)
- **Decision**: Physical USB port path
- **Rationale**: 
  - USB hubs in use (Genesys Logic GL3523) lack unique serial numbers
  - Physical port mapping is intuitive for lab organization
  - Prevents issues when replacing identical adapters
  - Path format (e.g., `1-10.1.3`) directly maps to physical topology

---

## D002: Run on Ubuntu dev machine instead of dedicated SBC

- **Date**: 2024-12-31
- **Context**: Originally planned to use Pine64 A64+ as dedicated lab controller
- **Options Considered**:
  1. Dedicated Pine64 SBC
  2. Ubuntu development machine
- **Decision**: Ubuntu development machine
- **Rationale**:
  - Pine64 exhibited stability issues (kernel panics under load)
  - Dev machine is always on during work
  - More stable, proven hardware
  - Easier to maintain and update
  - One less device to manage
  - Can revisit dedicated hardware later if needed

---

## D003: Multi-client serial access approach

- **Date**: 2024-12-31
- **Context**: Need multiple users/agents to monitor same serial stream
- **Options Considered**:
  1. ser2net with `kickolduser: false`
  2. Custom proxy daemon with fan-out architecture
- **Decision**: Start with ser2net, add custom proxy in M6 if needed
- **Rationale**:
  - ser2net is simple and built-in
  - Handles basic multi-reader case
  - Custom proxy adds complexity
  - Defer until we understand actual usage patterns

---

## D004: Authentication approach for web UI and API

- **Date**: 2026-03-06
- **Context**: All 29 web endpoints were completely unprotected. Anyone with network access could control power, modify SBCs, and access serial consoles. Need authentication without adding new pip dependencies.
- **Options Considered**:
  1. Flask-Login with database-backed users
  2. Session-based web auth + API key auth using werkzeug.security (already bundled with Flask)
  3. OAuth2 / external identity provider
- **Decision**: Session-based web auth + API key auth using werkzeug.security and stdlib secrets/hmac
- **Rationale**:
  - No new dependencies — werkzeug.security ships with Flask, secrets/hmac are stdlib
  - Auth disabled by default — existing deployments and all existing tests continue working unchanged
  - Secure by default when enabled — `before_request` hook protects all routes; new routes are automatically protected
  - Web UI uses session cookies with CSRF tokens on all state-changing forms
  - API uses `X-API-Key` header with constant-time comparison (`hmac.compare_digest`)
  - `/api/health` remains open for monitoring tools
  - Users defined in config YAML — simple, no database migration needed
  - CLI provides user management commands for generating hashes and keys

---

## D005: Native HTTPS via Flask ssl_context

- **Date**: 2026-03-28
- **Context**: Web UI transmits credentials (when auth is enabled) over plain HTTP. Need HTTPS without requiring additional infrastructure.
- **Options Considered**:
  1. Reverse proxy (nginx/Caddy) in front of Flask
  2. Native SSL via Flask's `ssl_context` parameter
  3. Both (native + documented reverse proxy)
- **Decision**: Native SSL via Flask's `ssl_context` with self-signed certificates
- **Rationale**:
  - Zero additional dependencies or services — Flask/Werkzeug supports `ssl_context` natively
  - Simple for lab environments: generate a self-signed cert, add paths to config
  - CLI flags (`--cert`/`--key`) for ad-hoc use, config section (`web:`) for systemd
  - Reverse proxy remains recommended for internet-facing deployments but is not required

---

## D006: Kasa Smart Power Strip support via auto-detection

- **Date**: 2026-03-28
- **Context**: TP-Link Kasa HS300 power strip added to lab. Existing `KasaController` used `SmartPlug` class and ignored `plug_index`, so multi-outlet strips were not supported.
- **Options Considered**:
  1. Separate `KasaStripController` subclass
  2. Update `KasaController` to auto-detect device type via `Discover.discover_single()`
- **Decision**: Auto-detection in single `KasaController` class
- **Rationale**:
  - `Discover.discover_single()` returns the correct device type automatically
  - `device.children` provides outlet access for strips; single plugs have no children
  - No need for users to specify device type — `plug_index` is sufficient
  - TP-Link cloud credentials added to config (`kasa:` section) for KLAP-authenticated devices
  - Note (superseded, see the update below): HS300 HW v2.0 firmware 1.1.2+ has known KLAP auth issues; workaround is Tapo app "Third Party Compatibility" toggle
  - Update (2026-10-28): the HS300 firmware 1.1.2 failures were python-kasa < 0.12 using KLAP v1 for IOT devices on KLAP login version 2. The `kasa` extra requires python-kasa >= 0.12 on Python 3.11+; 3.10 can't use 0.12 and stays affected

---

## D007: Two-tier serial device management

- **Date**: 2026-03-28
- **Context**: USB-serial adapters were managed via manual YAML file editing (port-mapping.yaml), requiring udev rule regeneration scripts. Adding/removing adapters as projects change was excessive overhead.
- **Options Considered**:
  1. Keep YAML-based workflow, add CLI to edit the YAML
  2. Move device registry to the database with CLI management and separate assignment aliases
- **Decision**: Database-backed two-tier model — serial devices (physical adapters) and port assignments (SBC connections with aliases)
- **Rationale**:
  - Devices registered once with generic names (e.g., `port-1`), reusable across SBCs
  - Assignments get meaningful aliases (e.g., `jetson-console`) that travel with the SBC, not the adapter
  - Udev rules auto-generated from database via `labctl serial udev --install`
  - Pure-Python USB discovery via `/sys` and `udevadm` — no external script dependency
  - Schema v2 migration is additive (ALTER TABLE ADD COLUMN) — preserves existing data
  - `labctl connect` resolves by alias → SBC name → filesystem path for flexibility

---

## D008: Systemd service permissions for ping and udev

- **Date**: 2026-03-28
- **Context**: Monitor daemon's health checks failed to ping SBCs due to systemd's `NoNewPrivileges=yes` blocking ping's `cap_net_raw` capability. Udev rule installation and ser2net restart required sudo.
- **Options Considered**:
  1. Remove all systemd security hardening
  2. Targeted capability grants and group permissions
- **Decision**: Targeted permissions — `AmbientCapabilities=CAP_NET_RAW` for monitor, group-writable udev rules file, sudoers entries for udevadm and ser2net restart
- **Rationale**:
  - Minimal privilege escalation — only CAP_NET_RAW for ping, not full root
  - Group-writable rules file avoids sudo for file writes
  - Passwordless sudoers entries scoped to specific commands only
  - Other systemd hardening (ProtectSystem, ProtectHome, PrivateTmp) preserved

---

## D008b: Sudo for SD card mount/flash operations

- **Date**: 2026-04-02
- **Context**: SDWire file operations (`mount`, `umount`, `dd`, `sync`,
  `partprobe`) require root. The MCP server and CLI run as unprivileged users
  (`labctl` service, `john` interactive).
- **Options Considered**:
  1. Run MCP server as root
  2. Sudoers rules for specific commands
  3. udisks2 for mounting
- **Decision**: Passwordless sudoers rules in `/etc/sudoers.d/labctl` for
  `mount`, `umount`, `dd`, `sync`, and `partprobe`. The controller prefixes
  those privileged commands with `sudo`. Mount uses `-o uid=<user>,gid=<group>`
  so the calling user can write to FAT partitions.
- **Rationale**:
  - Minimal privilege — only the specific SDWire commands, not full root
  - Consistent with D008's approach for udevadm/ser2net
  - udisks2 would add a dependency and doesn't cover dd/sync/partprobe
  - FAT uid/gid mount option avoids needing sudo for the file copy itself
  - The implementation uses the Python `sdwire` library directly, not
    `sd-mux-ctrl`, so no extra SD mux binary needs sudo access

---

## D009: MCP server for AI assistant integration

- **Date**: 2026-03-28
- **Context**: AI assistants (Claude Desktop, Claude Code) can manage external systems via the Model Context Protocol. Exposing lab resources through MCP enables AI-assisted lab management — debugging SBCs, checking health, controlling power — through natural language.
- **Options Considered**:
  1. Expose the existing REST API directly (requires AI to know HTTP endpoints)
  2. Build an MCP server as a thin wrapper around the existing ResourceManager
  3. Build a standalone MCP service with its own data layer
- **Decision**: MCP server as thin wrapper using the official `mcp` Python SDK's FastMCP API
- **Rationale**:
  - Zero duplicated business logic — MCP tools/resources call the same manager methods as the CLI and web API
  - FastMCP generates JSON Schema from type hints and docstrings automatically
  - stdio transport for local use (standard for Claude Desktop/Code), HTTP available for remote
  - Resources for read-only data (SBC list, power state, health), tools for mutations (power control, SBC management)
  - Prompts provide guided workflows (debug-sbc, lab-report) for common tasks
  - `mcp` is an optional dependency — doesn't affect existing installations
  - See `docs/MCP_SERVER.md` for full architecture documentation

---

## D010: SDWire SD card multiplexer integration

- **Date**: 2026-03-31
- **Context**: Lab uses SDWire and SDWireC devices to switch SD cards between SBCs and the dev machine for automated flashing, eliminating manual SD card swapping.
- **Options Considered**:
  1. Shell out to `sd-mux-ctrl` C++ tool
  2. Use the `sdwire` Python library directly
- **Decision**: Use the `sdwire` Python library as an optional dependency
- **Rationale**:
  - Pure Python — no need to build C++ tools from source
  - Supports all three device types (SDWire, SDWireC, SDWire3) with a unified API
  - Provides block device mapping for automated image flashing
  - Same pattern as other optional hardware (Kasa, MCP) — graceful ImportError handling
  - `labctl sdwire flash` command automates the full workflow: switch to host, write image, switch to DUT, power cycle

---

## D011: mcp 2.x SDK migration — serialized tools and explicit tool annotations

- **Date**: 2026-09-29
- **Context**: `mcp>=1.0` began resolving to mcp 2.2, where `FastMCP` became `mcp.server.mcpserver.MCPServer`. Two 2.x behavior changes matter for labctl: (a) sync tool *and resource* handlers now run on worker threads instead of inline on the event loop, so they can run concurrently; (b) MCP clients increasingly use tool annotations (`readOnlyHint`, `destructiveHint`, ...) to decide what to auto-approve, and the spec defaults `destructiveHint`/`openWorldHint` to *true* when unset.
- **Options Considered**:
  1. Migrate and allow concurrent tool calls
  2. Migrate and keep 1.x one-call-at-a-time semantics with a process-wide lock
  3. Pin `mcp<2`
- **Decision**: Option 2. Pin `mcp>=2.2,<3`; a process-wide `_HARDWARE_LOCK` is held for every tool call (via `_with_mcp_activity`; since D017, read-only meter reads excepted) and for every resource that touches hardware (`@_serialized`: `lab://power/{sbc}`, `lab://health/{sbc}`, `lab://status`). Every tool carries a `ToolAnnotations` entry from a single table (`_TOOL_ANNOTATION_TABLE` in `mcp_server.py`) with all five fields explicit; a unit test fails if any registered tool lacks an entry or the table has stale ones.
- **Rationale**:
  - Tools drive shared physical hardware; concurrent `power_cycle` + `flash_image` on one SBC is unsafe, and per-SBC locking is a larger design question (see issue #7). The lock is behavior-identical to 1.x.
  - Hardware-touching resources take the same lock: a `lab://status` read polls every power plug and would otherwise interleave with a `power_cycle` on the same plug. A unit test fails if a resource that references hardware APIs is not `@_serialized`.
  - DB-only resources (11 of 14) and prompts stay unlocked — per-call SQLite connections make concurrent reads safe, and they no longer wait behind long tools such as `boot_test` (a small, deliberate improvement over 1.x).
  - One reviewable table keeps the read-only/destructive classification auditable. Ambiguous tools (`serial_send`, `boot_test`, binding verbs whose purpose is free text) are classified conservatively as destructive. `sdwire_ls`/`sdwire_cat`/`sdwire_info` only read files but were classified destructive: they moved the SD mux (host, then always DUT) and the power guard passed when the SBC had no plug (revised 2026-10-05 after code review of PR #12). Phase 1 workstream 1 made them side-effect free (read a host-side card in place; switch a DUT-side card only when the board is known OFF, else refuse), and they are read-only again.

---

## D012: Phase 1 safety model — confirmation tokens, path allowlist, MCP auth, read-only tier

- **Date**: 2026-10-07
- **Context**: Phase 1 (safety) of the public release. MCP over HTTP had no auth (safe only because it binds loopback by default), tool annotations are client-side hints the server never enforces, and four tools accept host filesystem paths (`flash_image`, `sdwire_update`, `boot_test`). Issue #7 asks which operations mutate state and whether to support a read-only access tier.
- **Decisions** (the user accepted all four recommendations):
  1. **Destructive MCP tools use a two-step confirmation token.** Called without a token, a destructive tool performs nothing and returns a plan plus a short-lived, single-use token bound to the tool name and its exact arguments; calling again with that token executes. Rejected: a plain `confirm=true` flag, which an agent can pass on the first call without ever seeing the plan.
  2. **Host path allowlist, deny-all until configured.** New `mcp.allowed_read_paths` / `mcp.allowed_write_paths`; paths are resolved (symlinks, `..`) before the prefix check. Install/update scripts create and configure a default `/var/lib/labctl/images`. The CLI is exempt (it already runs with the invoking user's permissions). Rejected: a built-in default allowlist, which would silently grant access on hosts where nobody configured it.
  3. **MCP HTTP auth reuses the web users' API keys** as bearer tokens via the SDK's `token_verifier` hook: one credential store, one place to revoke. A non-loopback `--host` is refused unless auth is enabled; allowed `Host` headers become configurable for reverse proxies. Rejected: a separate MCP-only token list.
  4. **Read-only tier (#7): documentation only for now.** Every CLI command and MCP tool is classified (read / DB write / shared-resource lock / destructive) in `docs/`; no enforced read-only tier yet, since it needs WAL/directory-permission work for non-group readers.
- **Rationale**: server-side enforcement where it matters (destructive actions, host paths, network exposure), defaults that fail closed, and no second credential system to maintain.
- **Follow-up decisions (2026-10-08, WS3)**:
  - Destructive CLI commands ask for confirmation **only on an interactive terminal** (with `--yes` to skip); callers without a terminal on stdin (cron, CI, systemd, pipes, agents' tool calls) run unchanged; scripts started from an interactive shell inherit the terminal and must pass `--yes`. Rejected: always requiring `--yes`, which would break existing scripts and agent workflows. The commands that delete records or act on every board keep a stricter rule: `remove`, `sdwire remove`, `serial remove`, `actuator remove` and `power-all` ask only on a terminal too, but without one they refuse unless `--yes` rather than go ahead unasked (#41; `serial remove` through `destructive_command(..., strict=True)`).
  - `serial_send` keeps MCP confirmation **on** by default even though it doubles the calls for console work; operators opt out with `mcp.confirm_exempt: [serial_send]`.
- **Follow-up decisions (2026-10-08, WS4)**:
  - MCP HTTP auth follows the existing `auth.enabled` switch (no separate MCP setting): enabled means every HTTP request needs a user's API key, on loopback too, since other local users can reach 127.0.0.1. Disabled keeps today's unauthenticated loopback server. `auth.enabled` with no API key at all refuses to start rather than run a server nobody can use. No override flag for an unauthenticated non-loopback bind: a proxy on the same host can use loopback.
  - Keys are re-read from the config per request (revocation without restart). The config file loaded at startup is pinned, as with `-c`, so a broken or missing file fails closed instead of falling back to another config. Sessions are bound to the authenticating user by the SDK, and confirm tokens to the user they were issued to.
  - Non-loopback binds check `Host` only when `mcp.allowed_hosts` is set (warning otherwise): the reachable names can't be guessed, and auth is mandatory there.
- **Follow-up decision (2026-10-10, WS5)**: a running MCP server **snapshots its config at startup** and uses it until restarted (database, allowlists, confirmation, actuator gate, Kasa, health); only API keys are re-read per request, from the startup file only, so revocation is immediate and a broken file refuses every key. Over HTTP the server refuses to start if a config file it should read can't be loaded. Rejected: live per-call reloads with pinning and a last-good fallback, which kept producing edge cases (mid-edit and truncated saves, fallback-file selection, log floods) without a use case that needs config changes to apply without a restart; `update.sh` restarts the services anyway.

---

## D013: Claim enforcement on every surface, operator and agent roles

- **Date**: 2026-10-13
- **Context**: Several Claude Code agents share the lab, each with its own API key (docs/CLAUDE_CODE_AGENTS.md). Claims only stopped other users' *operating* MCP tools: the CLI, web UI and REST API ignored them, configuration-changing MCP tools (plugs, ports, SDWire assignment, bindings, actuators) didn't check them, and any agent could `force_release_sbc` another's claim. The same user over MCP and REST counted as two claimants.
- **Decisions** (the user accepted all four recommendations):
  1. **Per-user role** in `auth.users`: `role: operator` or `role: agent`; a missing role means operator, so existing configs keep working. Only operators may force-release a claim or override one (REST/web); agents can only ask (`request_sbc_release`). Without auth (stdio, unauthenticated loopback HTTP, auth disabled) every caller is an operator, as today.
  2. **CLI refuses** board-changing commands on a board someone else has claimed, naming the holder; an explicit override flag acts anyway and is recorded in the activity log.
  3. **Web UI and REST refuse** too (REST: 409 `sbc_claimed`); the claim owner's own key or login is allowed, and operators can override explicitly, logged.
  4. **`claims.require_claim`** (opt-in, default off): MCP and REST calls that change a board refuse unless the caller holds its claim.
- **Also**: claims record the authenticated **owner** username (schema v9), so one user is one claimant across MCP server restarts (and, once REST records owners, across MCP and REST); configuration-changing MCP tools check claims; HTTP MCP sessions are labelled `mcp-http`; REST claims are to stop embedding an API-key prefix in the session ID.
- **Delivery**: three PRs in order — core + MCP (roles, owners, `require_claim` for MCP), then the CLI checks, then web/REST checks (with `require_claim` for REST, owners on REST claims and the session-ID change). Until the last two land, only MCP enforces claims.
- **Follow-up (2026-10-15, part 3)**: web and REST callers are identified by user (`web:<user>`, owner = username) so one user is one claimant on every surface; without auth they share one operator identity, as unauthenticated MCP does. `require_claim` applies to REST but not the web UI, whose users are people (like the CLI's). The web UI's override is a confirmation page that repeats the refused form with `override_claim`, shown to operators only.
- **Rationale**: claims are the mechanism that keeps agents apart, so every surface that can change a board has to honour them; roles make the override a privilege instead of an honour system, with defaults that keep existing single-user setups unchanged.

## D014: Image uploads over MCP HTTP, and TLS for the MCP server

- **Date**: 2026-10-21
- **Context**: An agent working on SLM-OS couldn't deploy a fresh build: `sdwire_update`, `flash_image` and `boot_test` read host files only inside `mcp.allowed_read_paths` (D012), and nothing over MCP can put a file there. The user also wants to develop on a workstation and use the lab host's labctl remotely, which needs the MCP connection protected in transit.
- **Constraint**: a tool's arguments are text the model writes token by token, so a disk image can't be a tool argument; the bytes have to travel over plain HTTP, sent by the agent's own shell.
- **Decisions** (the user chose both recommendations):
  1. **Upload route on the MCP HTTP server** (`PUT /images/<name>`, same port and API key as `/mcp`), into `mcp.upload_dir` (default empty: off). Tools take an uploaded image's bare name; `list_images` / `delete_image` tools. Rejected: a REST endpoint on `labctl web` (a remote agent would need two endpoints and credentials configured), and both (more surface for no gain).
  2. **TLS in `labctl mcp`** (`--cert`/`--key`, or `mcp.cert_file`/`key_file`), in the same change. Rejected: SSH tunnel only, or TLS later.
- **Rules**: bare names only (no paths, no leading dot); `Content-Length` required, `mcp.max_upload_mb` (8192) and 1 GiB left free checked before writing; temp file renamed into place only when complete (and matching `?sha256=`); replacing needs `?overwrite=1` and, like deleting, is allowed to the uploader or an operator only (files placed another way: operators only), recorded in a new `images` table (schema v10); every upload, accepted or refused, and every deletion in the activity log. The SDK serves custom routes without its auth or Host checks, so the route applies both itself.
- **Rationale**: one remote endpoint and credential per agent; the allowlist stays the only way tools reach host files (an upload directory outside it is useless, and startup warns); agents can't clobber each other's builds, the same concern claims address for boards.

## D015: Claims held for an MCP session; claim status in every result

- **Date**: 2026-11-08
- **Context**: #73. On SLM-OS #475 a 120-minute claim on jetson-nano-2 lapsed while the agent worked over SSH and on the host; an hour of work then ran on the unclaimed board, and nothing said so until a sub-agent's `get_claim` showed `claimed=false`. Calls on the board already renewed the claim (`check_claim` heartbeats the holder's claim), so the gap was work that never touched a labctl tool.
- **Decisions**:
  1. **`claim_sbc(hold="session")`**, stored as `claims.hold` (schema v15), with `duration_seconds` as the heartbeat window (`claims.session_timeout_minutes`, default 30, kept within the claim duration bounds). The rest of the claim code (expiry, sweep, keepalive, display of `expires_at`) works unchanged on that window.
  2. **What counts as a heartbeat depends on the transport.** stdio: the server process heartbeats its session's claims every 30 s from the sweep thread, because one stdio process is one client; the agent going away closes stdin, the server exits and releases them (verified end to end) (since #85, D016, they end as `session-lost` rather than released, so the next holder's custody says so), and the thread stops heartbeating once the server is re-parented (the client is gone but the pipe stayed open). HTTP: the server is shared and per-user sessions outlive connections, so only the user's own tool calls (any tool) heartbeat it; an unauthenticated HTTP server refuses session holds, since its clients are one identity.
  3. **A session claim whose process looks dead is not released early.** The sweep waits for its deadline (the heartbeat window) as for any claim: a PID can look gone or reused from another PID namespace (an MCP server in a container sharing the database), and releasing a live agent's claim is worse than holding a dead one's for the window. (First version released stdio ones at once; changed in review.)
  4. **Status and warnings in every MCP result, as a second content block** (a JSON object), added where tools are registered (`_LabctlMCPServer.add_tool`), so no tool changes and its own output (first block and structured `result`) is never altered: JSON arrays stay parseable, console captures and card files stay clean. The same object is in the structured result as `claim_notices` (the output schema doesn't forbid extra keys), for clients that read only that. (First version merged keys into JSON objects and appended lines to text; changed in review.) A lapse is news for 24 hours (`LAPSE_NOTICE_SECONDS`, which `require_claim` refusals use too): on every call about its board until the board is claimed again, and once (per server process) elsewhere. Claims of others, claims the caller released, and labs where nobody claims see no change. A fixed claim warns under min(10 min, half its duration).
  5. **Strict mode is the existing `claims.require_claim`**; no `require_for_mutation` alias. Its refusal now names the caller's lapsed claim.
- **Rejected**: capping a session claim at `max_duration_minutes` (renewals were never capped, and a dead session is what must not hold a board, which the heartbeat covers); heartbeating HTTP session claims from the server process (it would keep a dead agent's claim forever); FastMCP per-connection session IDs for HTTP (still deferred from claims Phase B).

## D016: Device custody, Phase 1: informative, self-asserted, on every surface

- **Date**: 2026-12-07
- **Context**: #85, Phase 1 of the custody spec #84 (the spec wins on conflicts). A holder who comes back to a board can't tell whether anyone touched it since their claim ended: claims expire, other agents claim and release, and actions happen outside claims. Phases 2 (#86) and 3 (#87) and the deferred items (#88) build on this.
- **Decisions**:
  1. **Custody is informative only.** It never blocks a claim or an action; a failed custody lookup after a claim leaves the claim standing and reports `custody: {"error", "message"}`.
  2. **`custody_id` is self-asserted and separate from `ClaimActor`.** It names who you are for custody (at most 128 characters) and grants no claim rights; claim checks are unchanged (D013, D015). Defaults: stdio MCP the session ID; HTTP MCP `<session>#<first 16 hex of SHA-256 of the mcp-session-id>`, so two connections under one API key are different holders (a reconnect is a new identity) and the transport id itself is never shown; CLI `cli:<user>`; REST `api:<user>`.
  3. **One identity rule on every surface**, for `claim_sbc`'s `custody` and a bare custody query: (1) your own open claim's `custody_id` (an explicit different one on a re-claim is not applied, and a `note` says so: your own claim is never another holder to you); (2) else the explicit `custody_id`; (3) else, MCP only, the id remembered for this connection and board (set by a claim that claimed or found the board held, kept by a bare claim, forgotten by passing the default; at most 1024 entries); (4) else the default. The CLI and REST apply it statelessly (steps 1, 2, 4).
  4. **Baseline and completeness.** The baseline is when your last claim on the board ended. With no baseline, or one older than the history kept (min(`auto_prune_released_after_days`, the 30-day activity retention)), the window starts at the horizon, `activity_since_your_release` is true and `history_complete` false: assume anything happened.
  5. **Actions are tied to claims by actor, not by `custody_id`**, so your own actions between your claims count as activity, and actions by another connection of the same HTTP user are credited to the claim it shares.
  6. **Shared hardware is echoed.** An action on an SDWire, serial port or relay channel that several boards share is recorded on each of them (`record_on_sharers`, `Target.run_shared`), including boot tests; a deleted binding is placed by `entity_id`, and when both binding and board are gone, by name prefix (a false positive in the safe direction).
  7. **Schema v16** adds `claims.custody_id`, the release statement columns and `release_observed`, plus indexes for the custody queries; existing claims are backfilled. All reads of one custody record use one snapshot. Claim ends are stored to the microsecond, and an expired claim's end is its deadline.
  8. **Size.** `claim_sbc`'s block stays under 1.5 KB (at most 5 holders with a "+N more" count from SQL, ids shortened in the middle); without a baseline it loads only the newest holders and the claims needed to attribute actions. `get_custody` is the full record with no paging; `since` narrows it, and a `since` out of range is `invalid_since`.
  9. **Server exit.** stdio exit, and HTTP normal exit or SIGINT, end the server's sessions' claims as `session-lost` (actor `daemon:mcp`). HTTP SIGTERM (a service restart) leaves them open: with API keys the same user adopts them (D013); without, they hold until they expire or `force_release_sbc`.
  10. **REST bodies** are read as JSON whatever the content type; a non-object is 400; a form body is ignored unless it carries a custody or statement field, which is 400 (`field: "body"`) rather than silently dropped.
- **Limitation**: only activity recorded through labctl is reported, not SSH into the board, direct ser2net connections or work at the bench; the docs say to compare the last fingerprint with the board.
- **Rejected**: blocking a claim on unknown custody (the spec makes custody advisory); tying actions to claims by `custody_id` (an action records the actor, and a holder's own work between claims would vanish); ending HTTP claims on SIGTERM (a routine service restart would cost every agent its board; overrode a review suggestion); remembering ids on the CLI and REST (no session to key them on); paging `get_custody` (`since` is enough for Phase 1).

---

_Template for new decisions:_

```markdown
## DXXX: <Title>

- **Date**: YYYY-MM-DD
- **Context**: <Why this decision was needed>
- **Options Considered**:
  1. <Option 1>
  2. <Option 2>
- **Decision**: <What was chosen>
- **Rationale**: <Why this option was selected>
```

## D017: Power readings: an optional metering interface, read at the wall, timed by labctl's clock

- **Date**: 2026-12-08
- **Context**: #94. SLM-OS benchmarks need power per OS on the same board (tokens per joule), and only the wall can be measured the same way whatever OS runs. The lab's boards are on a Kasa HS300 with per-outlet meters. A hardware test on 2026-12-07 measured it: readings refresh about every 0.32 s; one request reads one outlet (a request naming several `child_ids` answers for the first only); a request takes 110–160 ms and the strip serves about 6 requests a second in all; one persistent KLAP session polled at 3 Hz for 6 minutes with no errors while another outlet was switched 7 times.
- **Decisions**:
  1. **Metering is an optional interface** (`PowerMeter`, beside `PowerController`), not a method every controller must stub. Tools check `isinstance`; a controller that opts in may still meet a device without a meter and raises `MeteringNotSupportedError` (a `RuntimeError`, so the retry loops re-raise it at once). Adding a backend changes no tool signature.
  2. **Detected, not configured.** Whether a plug meters is asked of the device, not stored as a per-board flag that could go stale: an IOT device (HS300, KP115) by `ENE` in its sysinfo `feature`, a SMART device by python-kasa's Energy module.
  3. **One response shape on every surface** (`labctl.power.metering.read_sbc_power`): MCP `power_read`, CLI `power read`, REST `GET /sbcs/<name>/power/reading`, with one error mapping (`error_code`: `no_power_plug`, `not_metering`, `missing_extra`, `read_failed` only for a failure of the hardware read itself (`PowerReadError`), `internal_error` for labctl's own faults; plus `sbc_not_found`), also for `--json` errors. The error body follows each surface's convention: MCP and `--json` give `{"error": <code>, "message", "sbc_name"}`; REST, like the rest of the REST API, gives `{"error": <message>, "code", "sbc_name"}`.
  4. **labctl's clock brackets windows.** Every reading carries `server_time`; agents bracket a workload with it rather than their own clock, which may be another machine's.
  5. **Reads skip MCP's hardware lock.** `power_read` runs under `_with_mcp_read_activity`: the session attribution and claim heartbeat of every tool, without `_HARDWARE_LOCK` (an exception to D011's lock on every tool call, limited to the read-only tools in `_UNLOCKED_READ_TOOLS`; the decorator refuses any other). Under the lock a read would wait out another board's minutes-long `boot_test`, skewing the `server_time` an agent brackets a benchmark with. The strip's own lock (`_get_host_lock`, per process) still keeps it from overlapping switching on that strip within the MCP server; across labctl processes reads, like switches, are not serialized. And the database opens a connection per call (WAL), as labctl's processes already share it. Part 2's stored-reading queries follow the same rule.
  6. **Reads are not claim-gated and not audited.** They change nothing; a measurement window (part 2) will be recorded, off custody's state-changing allowlist so it never marks a board as touched.
  7. **Part 1 reads on demand** (one connection per read, under the per-host lock, like a switch). On an IOT device it sends only the sysinfo and the outlet's `emeter.get_realtime`, not python-kasa's `update()`; SMART devices go through python-kasa's Energy module. Windowed sampling (part 2) will use one long-lived connection per strip with a request budget shared by every outlet and by switching, querying `get_realtime` per outlet directly rather than through python-kasa's `update()` (1 + N requests plus usage statistics), and keeping readings in SQLite so a window survives a restart.
  8. **Part 2: the monitor daemon samples, a slow baseline plus watches** (agreed 2026-12-08). The poller is a thread in `labctl monitor`, an always-on process that already does periodic hardware work, so there is no new service. Every metered outlet is read about every 5 s at all times, so a window can be asked for after the fact; `power_watch(sbc, minutes)` raises one outlet to about 3 Hz (the HS300's refresh rate) for benchmarks. One device gets at most 4 queries a second (`strip_queries_per_second`), all outlets together, which leaves the rest of the HS300's ~6 for switching. A watched outlet goes ahead of the baseline, but a baseline outlet a whole interval overdue goes first. One open KLAP session per device, one `get_realtime` query per reading, the sysinfo re-read every 10 s; the poller doesn't take the per-strip switching lock (an open session adds no handshakes). Other metering devices are read with `read_power()`, at most 1 Hz.
  9. **Samples are stored (schema v17) and kept 7 days.** `power_samples` holds one row per board on the outlet (a shared outlet's reading is stored for each); `power_watches` the watches; `power_poller` one heartbeat row with the poller's per-board state. Samples past `retention_days` are deleted hourly. Readings survive a restart, so a window from before one still works.
  10. **"No poller" is an error, not an empty window.** The poller's heartbeat (every 5 s, stale after 30 s, removed when it stops) tells the two apart: no poller and no readings is `no_poller`; readings without a poller carry a `warning`. The heartbeat row is claimed in one write transaction (free when absent, stale or its own; pollers are told apart by a random id per process, so after a crash the next one waits for the old heartbeat to go stale), on start and on every heartbeat: a second poller waits, and one that finds the row taken by another (it stalled past 30 s) stops sampling and waits, storing only the readings it took before the other could have claimed the row, so readings are never stored twice. A reading of a board deleted since it was taken is skipped, not a failed batch. Window math and `watch_hz` come from the config the poller reports in its heartbeat, not the reader's (the daemon may load another config file).
  11. **Energy is trapezoidal over covered time, and coverage is explicit.** Two readings at most three baseline intervals apart cover the time between them; `energy_joules` integrates over covered time only, `mean_watts` divides by it, and the gaps are listed. The readings just outside the window carry its edges. Windows are at most 7 days.
  12. **`power_samples` follows the read rule; `power_watch` is recorded but not counted.** `power_samples` skips MCP's hardware lock (decision 5) and is neither claim-gated nor audited. `power_watch` writes a row, so it is recorded (`power_watch` / `power_unwatch`); it touches no hardware and is called just before a workload, so it skips the hardware lock too (`_UNLOCKED_READ_TOOLS` admits non-destructive tools that change no hardware); it isn't claim-gated, and custody ignores it (`CUSTODY_IGNORED_ACTIONS`): it changes how often labctl reads the outlet, not the board.
  13. **Part 3: the other surfaces call the same functions, and the dashboard reads only the database.** `labctl power samples` / `watch` and REST `GET /sbcs/<name>/power/samples` / `POST /sbcs/<name>/power/watch` call `sbc_window` / `sbc_watch`, so the fields and error codes match MCP's (REST in its own error convention, decision 3). The dashboard's watts come from `latest_power` (the newest stored reading per board, shown only within three baseline intervals, the limit a window counts as covered), refreshed every 5 s from a session-authenticated view route; it never asks a plug, since the poller already reads every metered outlet and the strip's budget is shared with switching. The CLI accepts a time ago (`10m`) for window times, turned into labctl's clock, since a person at the lab host has no `server_time` to hand. `labctl power measure` runs watch, bracket and window around a timed run or a command on the lab host, under its own watch identity (`<actor>#measure-<pid>-<start>`, the process start time telling it from a later process reusing the pid) so ending its watch leaves the caller's other watches running (SIGTERM and SIGHUP end the run like Ctrl-C, so the watch is still ended, and are passed on to the command, which gets 10 s before it is killed; a stop for the caller, `power watch --stop` or `minutes=0`, also ends the caller's own `#measure-` watches whose process is gone, the one a SIGKILL leaves, but not a measure still running; the command must follow `--`, so its options are never taken as labctl's; a SIGINT sent to labctl alone is passed on too, but not a Ctrl-C the terminal already delivered to the command (many tools read a second SIGINT as "force quit"); interrupts are held off while the command starts; Ctrl-C during the closing wait only stops the wait, and interrupts are held off from the end of the run until its first summary exists and ignored from the end of the wait to the exit; a signal already ignored (`nohup`) stays ignored; a command still running after the grace period gets SIGTERM, then SIGKILL; a measure whose watch ends before its run notes it); it refuses at the start when no poller is running or the outlet can't meter, rather than reporting an empty window at the end. Window queries are still not audited: `power_watch` already records that a board was being measured.
- **Rejected**: a per-board "meters power" flag (detected instead); the HS300's cumulative energy counter (whole watt-hours, too coarse); polling every outlet at the highest rate the budget allows (no outlet would get 3 Hz); polling only watched outlets (a window nobody watched in advance would be empty); a separate poller service (one more unit to install and restart, for no isolation the daemon's own thread doesn't give); a dashboard that reads plugs for its watts (more load on the strip for numbers the poller already stores); auditing every window query (reads, and `power_watch` already marks the measurement).

## D018: Device custody, Phase 2: declared changes, agent guidance, opt-in acknowledgement

- **Date**: 2026-12-12
- **Context**: #86, Phase 2 of the custody spec #84 (the spec wins on conflicts), built on Phase 1 (#85, D016). Agents may now change a board as a task needs, provided they leave it functional. The next holder needs to know what was changed, and an owner may want a claim on a board left broken to be a deliberate act.
- **Decisions**:
  1. **Schema v18.** `custody_changes` is its own table (`claim_id` references `claims` with `ON DELETE CASCADE`; the connection enables foreign keys). Declared changes are pruned with their claim and kept exactly as long as it is (D016's retention rule), and a claim stays one row. `sbcs.custody_ack_required` is `INTEGER NOT NULL DEFAULT 0` on `sbcs`, a per-board setting like `power_cycle_delay_seconds`: every existing board is off after the upgrade. The category `CHECK` lists `ChangeCategory`'s values, and a test checks they agree. The upgrade is tested from a vendored v17 schema with data.
  2. **`record_change` acts on the caller's own active claim, found through `ClaimActor` as `release_sbc` finds it**: the same session, or the same authenticated user from any session (D013), so a second HTTP connection of that user may declare on its claim. It never goes through `custody_id`, which grants no claim rights (D016 decision 2). There is no operator override: only the holder declares. The claim check, the per-claim cap, the insert and the heartbeat are one write transaction, so a release or expiry can't land between them, and a claim past its deadline is not active. Declarations are append-only.
  3. **Inputs are checked before the claim.** The category must be one of the fixed set; an unknown one is refused (`invalid_category`) with the valid list, quoting at most 64 characters of what was sent. The description is required, not blank, at most 1 KiB; the revert hint is optional (blank means none), at most 1 KiB; both are UTF-8 bytes, as the release statement measures, and text with no UTF-8 form (a lone surrogate) is refused naming the field (`invalid_change`). At most 100 changes per claim (`too_many_changes`, which points at each surface's release summary). Refusals for no claim or someone else's claim are `release_sbc`'s on each surface (codes, statuses, the `not_claimant` audit). A declaration heartbeats the claim (a claimant call about the board, D015) and is recorded as `record_change`, which custody ignores: it is always under the holder's claim and is shown as that holder's changes. The same UTF-8 check now refuses such text in a release statement, which used to fail with an internal error.
  4. **The MCP tool's text arguments are plain `str`** (the owner's choice). The MCP SDK JSON-parses any string argument not typed exactly `str`, which turned a description such as `{"BootOrder": "0001"}` or `null` into an object or a missing value. With exact `str`, text arrives as sent, the published schema marks `category` and `description` required and lists the categories, and no SDK internals are patched. The accepted cost: over MCP a missing, null or non-string category or description, or a null or non-string revert hint (left out or `""` means none), gets the SDK's own validation error instead of labctl's code. A wrong category string still gets `invalid_category` with the list, and the CLI and REST give labctl's codes for every input.
  5. **Declared changes are shown under their holder.** `get_custody`, `labctl custody` and the REST custody route list every change of every holder (`category`, `description`, `revert_hint`, `recorded_at`; an empty list when none). `claim_sbc`'s compact block has `changes` only on listed holders that declared some (`recorded_at` left out, `revert_hint` only when set, texts capped), so a block without declared changes is byte-for-byte Phase 1's. It stays within 1.5 KB: a holder's texts become an integer count (oldest holder first) before any holder is dropped, and come back where they fit after the later steps. The worst case is accounted at 1528 of 1536 bytes. All reads of one custody record, changes included, use one snapshot (D016 decision 7), and the compact block loads changes only for the holders it lists.
  6. **The acknowledgement amends D016 decision 1** ("never blocks a claim"). It is off by default and opt-in per board (`custody_ack_required`, set through MCP `update_sbc`, `labctl edit --[no-]custody-ack-required`, the REST SBC update, the web edit form, and `labctl export`/`import`). It blocks a claim, never an action. With it off, behaviour is byte-for-byte Phase 1 (results, errors, activity rows), and `acknowledge_nonfunctional` is accepted and ignored.
  7. **Only a `functional: no` statement triggers it, and only a statement clears it.** The condition is that the board's most recent claim that ended with a release statement (the claim `last_fingerprint` comes from) said `functional: no`. A later `yes` or `unknown` clears it; a plain release stores `unknown`, so it clears it too. A claim that ended without a statement (expired, session-lost, force-released) says nothing about the board, so it neither triggers nor clears it: after A releases `no` and B's acknowledged claim expires, C must still acknowledge, and C's refusal names A's release. This is how #84 §7's "clears when a later claim ends with a statement other than functional: no" reads; if an expired claim cleared it, a board marked broken would become claimable without anyone saying it was fixed. Everyone acknowledges, including the holder that released `no`. A call that finds the caller already holding the board is not refused; re-claiming one's own expired claim is.
  8. **Atomic and fail-closed.** The setting and the last statement are read inside `claim_sbc`'s write transaction, after the conflict check and before the insert, so a release or a settings edit can't land between them. If that lookup fails, the claim fails like any database error during the insert: no claim, an internal error, not a refusal and not audited. That is fail-closed, deliberately: the setting exists so that a board known broken isn't taken without an acknowledgement, and a database that can't answer this query can't record the claim either. D016 decision 1's "a failed lookup leaves the claim standing" is unchanged: it is about the custody block computed after a claim (and after a refusal), not this gate.
  9. **The refusal and the records.** The error code is `nonfunctional_unacknowledged` on every surface, with `last_release` (claim id, agent, custody id, when, functional state) and the caller's compact custody block (Phase 1's identity rule; if it fails, `custody: {error, message}` and the refusal stands). MCP returns it as its error object, REST as a 409, and the CLI prints the custody notice, the message and a hint naming `--acknowledge-nonfunctional`, exiting 1 (`labctl claim` has no JSON mode). It is recorded as `claim_refused`, reason `nonfunctional_unacknowledged`, with the released claim's id. A refused claim changes nothing: its transaction, including its sweep of expired claims, is rolled back, and over MCP it remembers no custody_id. An acknowledged claim's `claim` activity row carries `acknowledged_nonfunctional` and the released claim's id, and its result says `acknowledged_nonfunctional: true`; the acknowledgement is not stored on the claim row. Passing the flag when none was needed records and returns nothing extra. The flag and the setting must be booleans (`invalid_acknowledge_nonfunctional`, `invalid_custody_ack_required`; a REST `null` flag is refused); over MCP both are strict booleans in the tool schema, so the SDK refuses anything else before the tool runs (an error result, "Input should be a valid boolean"; nothing claimed, changed or recorded): `"yes"`, `"on"`, `1`, `"1"`, and the strings `"true"`/`"false"` too (the SDK's JSON pre-parse leaves them strings), while `null` and the string `"null"` mean not given for `update_sbc` and are refused for `claim_sbc`.
  10. **No web acknowledgement step.** The web UI has no claim flow (only force-release), so #86's "confirmation step in the web UI's claim flow" has nothing to attach to. The web UI gets the setting in the SBC edit form (a marker field tells "unchecked" from "not sent", so editing other fields leaves it alone) and, on the SBC detail page, the "last released not functional" state with whether claims need an acknowledgement.
  11. **Agent guidance** (#84 §6) is in the MCP server instructions, the bundled deploy-and-test skill and the agents guide's snippet. It tells agents to change the board as needed but leave it functional, record each change, release with a statement and fingerprint, pass the same `custody_id` across a task's sessions, compare the fingerprint because custody reports only recorded activity, and acknowledge a refused claim only after reading its custody block.
  12. **REST bodies** follow D016 decision 10: `acknowledge_nonfunctional` (claim) and `category`, `description`, `revert_hint` (changes) are fields a form body may not carry.
- **Rejected**: storing declared changes as JSON on the claim row (unbounded row growth, no per-change time, and an append racing the release UPDATE); an expired or force-released claim clearing the condition (see 7); failing open when the gate's lookup fails (see 8); storing the acknowledgement on the claim row (the activity log records it, and nothing reads it back); a web claim flow just to host an acknowledgement step (out of scope; MCP, the CLI and REST have it); `Any`-typed MCP arguments with the published schema patched after registration (the SDK's JSON pre-parse mangled free text; see 4).

## D019: Device custody, Phase 3: the board's whole history on the dashboard, one status lookup for badges

- **Date**: 2026-12-13
- **Context**: #87, Phase 3 of the custody spec #84 (the spec wins on conflicts), on D016 and D018. The dashboard needs the board's history, not a caller's: `get_custody` is relative to a custody_id's last release, and #84 requires the dashboard to show the same data as the other surfaces, from one function.
- **Decisions**:
  1. **The page is nobody's custody.** `get_custody(..., board_history=True)` (keyword-only; a custody_id with it is a `TypeError`, and `custody_id=None` still raises `InvalidCustodyIdError`) has no identity: no claim is "own", so every claim in the window is a holder and no action is dropped as the caller's own work. A sentinel custody_id was rejected: custody ids are self-asserted and normalized, so any sentinel string could be stored by a caller, who would then vanish from the timeline. With no baseline the window starts at the horizon (D016 decision 4) and `history_complete` is false. The page shows one history note, the first of these that applies: (a) nothing recorded in the window (no holder, no action): "Nothing recorded since the board was added on <date>" when the board was added inside the window (`sbcs.created_at`), else "Nothing recorded since <horizon> (labctl keeps no older custody history)", and no table; (b) the board was added inside the window: "Since the board was added on <date>" (all its history is shown, so nothing is incomplete; this wins over (c)); (c) otherwise "History incomplete before <horizon>". Actions with no holder show the note, "No holders since <date>" and the actions, without a table. `activity_since_your_release` and `baseline` aren't shown; the warning reads "last holder …".
  2. **Agreement.** The page's holders, declared changes, recorded state, periods and action counts equal `labctl custody <sbc> --json` (no `--since`) and `GET /api/claims/<sbc>/custody` (no arguments), exactly (tested): the caller's default identity has no claim on the board, so its window starts at the horizon with no baseline, as the page's does. When that identity has claimed the board in the window, pass `--custody-id` with an id that has none.
  3. **`actions_by_period`.** The full block's `actions_since` counts the window per (actor, via) with no times, so it can't be placed between holders. Full blocks gain `actions_by_period`, from the same rows in `custody_block` (no other query): newest first, one entry per period with counted actions, `{from, to, during, actions}`, periods being each holder's window and the gaps between holders (a gap from the window's start has `from` = the block's `baseline`, null without one, rather than a horizon that moves with the clock). Summed, the counts equal `actions_since`. Additive on every full surface (MCP `get_custody`, `labctl custody --json`, REST); `claim_sbc`'s compact block is unchanged byte for byte.
  4. **A bound for the page.** The page renders at most 50 holders (5 shown, 45 behind "Show earlier holders", then a pointer to the CLI and REST). `get_custody(..., max_holders=N)` (full mode only) builds just the newest N holders and the claims that can attribute a row, as the compact path does, and loads changes for those N; it adds `holders_omitted` (from SQL) and `actions_before_listed`, and `actions_since` stays complete. Measured on 5000 claims in the window: about 450 ms unbounded, about 230 ms bounded; the rest is reading the window's activity rows. The CLI, REST and MCP don't pass it, so their output is unchanged.
  5. **Badges come from one batched lookup**, `ResourceManager.custody_status`, three queries for every board (no `get_custody` per board), exposed as the booleans `not_functional` and `no_statement`, and use two existing definitions, as #87 words it ("the most recent statement is `functional: no` or the last holder ended without a statement"), which can both hold: "Not functional" when the board's last release statement said `no` (D018 decision 7's statement, the one the claim gate reads, whatever `custody_ack_required` says; a later `yes` or `unknown` clears it, an end without a statement doesn't); "No statement" when the board's most recent ended claim ended without one (expired, including an unswept expiry, session-lost, force-released: the custody warning's rule, through the same `warning_text`); and "Ack needed to claim" when claims are enabled and Phase 2's acknowledgement condition holds; on the dashboard, a quiet "Ack required" when the board requires an acknowledgement and none is pending (#87's "indicator on boards with `custody_ack_required`"; the detail page states the setting in its Basic Information). After a `no` release and an expired claim, both "Not functional" and "No statement" show. On the detail page the block, `custody_status` and the last non-functional release are read in one snapshot and at one `now` (both `get_custody` and `custody_status` take it), so they can't disagree, even when a claim reaches its deadline while the page renders; the flagged holder is the timeline's newest `released` holder, matched by place, not by its end time (which is the deadline for a release recorded just past it).
  6. **Placement and layout.** The timeline is a full-width card below the detail grid, laid out as a table in the style of the status history (its `detail-table history-table` classes and tints, whose rules moved from that page into style.css): one row per holder with its holder (agent, shortened custody ID), window, how it ended, what it said (functional) and the number of declared changes; under it an expandable row (native `<details>`) with the reason, the release statement, the state at release, the declared changes, the fingerprint (on the holder it came from) and the actions by others during the claim; the actions outside any claim as a thin row between two holders. Each holder's two rows are one `<tbody>`, which the anchors target; the highlighted holders' details start open. The earlier holders are a second table behind "Show earlier holders". Both tables have fixed column widths (`table-layout: fixed`, one colgroup), so their columns line up: the Ended, Functional and Changes columns in rem, sized for their longest badge (FORCE-RELEASED, UNKNOWN) and header, and the holder and window sharing the rest, so no badge wraps (`white-space: nowrap`) or leaves its cell (checked in headless Chrome at 769, 800, 1024, 1100 and 1440 px; tested on the CSS), and the site's dark table borders (`var(--color-primary)`, as `.detail-table`; the status history keeps its own look). Under 900 px (not the site's 768 px: below about 850 px the five columns can't hold a cut custody id's 16-character tail whole beside the window's times and the badge columns) the same markup is restyled (CSS only): each holder is a stacked block, one line per field labelled from its `data-label` (Holder, Window, Ended, Functional, Changes; the header row is hidden, as each field carries its label), with its details and the actions between holders full width under it; nothing on the page scrolls sideways at 390 px (checked in headless Chrome: no custody element overflows; the navbar's own overflow is #119). A time keeps one line (the window breaks at its arrow); a long agent name or custody id is cut in the middle by the server (full text in the title) and the cut text wraps, with no CSS clipping, breaking after the "…" (`<wbr>`) before it breaks inside either part. The dashboard's board names wrap; its custody badges are compact (sentence case, "Ack needed") so that all three fit one line of a 320 px card. Under the page header one alert always says what is broken, also when the holder is shown: "Last released not functional" with its functional_state, "No statement" with how the last claim ended, and the acknowledgement needed to claim (claims enabled); each line links to its highlighted holder, or to the card when that holder is outside the rendered window. The card has no warning line of its own. Folded text has one marker: the declared changes have no bullets (a rule at their left) and "Show all" has no disclosure triangle. Each badge's holder is highlighted (the not-functional release in red, the claim that ended without a statement in amber) and each badge links to its own holder (`#custody-not-functional`, `#custody-no-statement`). Long agent names are cut in the middle (full name on hover), as custody ids are. With claims disabled the notice has no "Claiming" clause and there are no acknowledgement badges. Free text over 300 characters is collapsed with a native `<details>` ("Show all"); the fingerprint summary names its release ("from <agent> at <time>", or "from a release before <date>").
  7. **Access** is the REST custody route's: any authenticated user when auth is on (a logged-in session for the page, an API key for REST), no role check; open when auth is off.
  8. **Claims disabled.** The card says it shows actions only; holders recorded before claims were disabled are still shown, since hiding them would drop information and break agreement with the CLI.
  9. **Existing look only.** Jinja, style.css and native `<details>`; site classes (`detail-card`, `detail-table history-table`, `alert-*`, `status-badge` variants; `alert-warning` is new, in the style of `alert-success`/`alert-error`; the highlighted holders use the alerts' tints), the 768 px breakpoint; no JavaScript added. A long text's "Show all" swaps the preview for the full text with CSS only.
- **Limitation**: as every custody view, only activity recorded through labctl.
- **Rejected**: a sentinel custody_id (see 1); `custody_id=None` meaning "no identity" (it silently changed an error into a different answer on a public method); placing actions between holders in the template from a separate activity query (#87: no separate query; it could disagree with the CLI); a full `get_custody` per board on the dashboard (too expensive); badges from the last ended claim alone (a `functional: no` release followed by an expired claim would no longer read as broken on the board list); showing "history incomplete" only when something was pruned (pruned rows are gone, so labctl can't tell; the board's `created_at` is the one exact signal, and it is used); a new definition of "left broken" for badges; a browser-based layout test (no browser in CI; layout was checked by rendered screenshots in review).

## D020: Development code doesn't migrate a database unless its directory is allowed

- **Date**: 2026-12-13
- **Context**: #112. A sub-agent's probe ran a worktree's labctl (`PYTHONPATH=src`) without `-c`, loaded the production config, and upgraded the production database from v17 to v18; the deployed v17 services then refused it (`SchemaTooNewError`) until the new code was deployed. #113 added the process rule (AGENT_RULES 1.2) and `scripts/dev-scratch.sh`; this is the code guard behind it.
- **Decisions**:
  1. **Development code** is labctl whose package directory (`labctl.__file__`, resolved) is not inside the running interpreter's site-packages: `sysconfig` purelib and platlib, the system site-packages (`site.getsitepackages()`: a venv with system site packages, a distribution's dist-packages), and the user site-packages when the interpreter enables it (a `pip install --user` is an installed package too). That covers `PYTHONPATH=src` and editable installs (whose package directory is the source tree, also through a link tree). A normal install is not, including `/opt/labctl/venv`, which update.sh builds from a local checkout without `-e`. One function, `labctl.core.database.is_development_code()`.
  2. **Only a schema change on an existing database is guarded**: a migration (the stored version is below `SCHEMA_VERSION`), and creating the schema in an existing file that holds SQLite objects but no `schema_version` table. Opening a current database and creating a new one (a missing or empty file, or one holding only a header, as another process's first run leaves between its WAL pragma and its schema) are unchanged, as is `SchemaTooNewError`. `initialize()` now decides on a read-only connection first, then reads the version again before the WAL pragma, so a refused database's schema is unchanged and its file and WAL keep their bytes: a read-only connection can't write the header or checkpoint a crashed process's WAL frames into the file on close (only the `-shm` index, a cache, may be rebuilt; a WAL database with no `-wal`/`-shm` may be left with an empty `-wal` and a `-shm`, created with the database's mode, which the next process to close it last removes). If the file can't be opened read-only, the read-write probe decides, before anything is written.
  3. **The override is path-scoped**: `LABCTL_ALLOW_DEV_MIGRATION` holds directories, `os.pathsep`-separated. Development code may change the schema of a database whose resolved path (symlinks followed) is inside one of them and that has no other hard link. Entries are resolved too; relative entries and the filesystem root are ignored, so there is no "allow everything" value, and an empty variable allows nothing. A symlink or hard link inside an allowed directory can't bring another database in.
  4. **The refusal** is `DevMigrationRefusedError`, under a new base `DatabaseRefusedError` that `SchemaTooNewError` now also derives from; the front ends catch the base. Its message names the database, its schema version, the code's version and the variable. The CLI and `labctl web` report it as a Click error (exit 1, no traceback). The MCP server raises it as the SDK's `ResourceError` from `_get_manager()`: the SDK replaces an unexpected exception's message with just "Error executing tool X" and logs its traceback, while an anticipated error's message reaches the client (after that prefix for a tool; as the error for a resource) and is logged at INFO. This also gives `SchemaTooNewError` a readable message over MCP.
  5. **Wiring**: `tests/conftest.py` sets the variable to pytest's base temp (each xdist worker's own), so the suite, migration tests included, passes with no manual setup. `scripts/dev-scratch.sh` exports it as exactly the scratch DIR, replacing any inherited value. update.sh needs nothing: it installs the checkout as a normal package, every venv Python call runs with `-I` (so a caller's `PYTHONPATH` can't put the checkout first), and the only checkout file it loads is `config.py`, alone, which opens no database (tests pin all three). The restarted services, running the installed package, migrate as before.
  6. **Editable installs kept for real use** (README's install from source) count as development code too. Their users upgrade by listing the database's directory in the variable, or install without `-e`; the README and the refusal message say so. A source tree can't tell a kept database from production, and the incident's code was exactly such a checkout.
  7. **Not covered**: a non-editable install of a branch (a throwaway venv built with `pip install .`) is installed code and migrates whatever it is pointed at. AGENT_RULES 1.2's rule still applies to it.
- **Rejected**: a boolean `LABCTL_ALLOW_DEV_MIGRATION=1` (one inherited export would re-open production); skipping the guard for temporary directories (a probe's config can point anywhere); detecting editable installs from `direct_url.json` (the path test covers them and `PYTHONPATH` alike); refusing every write from development code (developers use scratch databases all the time); a hostname check (fragile).

## D021: The web UI pages are frozen; new features ship on the CLI and MCP; the REST API stays open

- **Date**: 2026-12-14
- **Context**: labctl is used through the MCP server (agents) and the CLI; the maintainer doesn't use the web interface. It costs the most to keep up: sessions, CSRF, templates, the REST API, screenshot-driven review loops, and its own bug list (#119). Custody Phase 3 (#87, PR #120) spent most of its extra iterations on layout. Every feature shipped three times: CLI, MCP and web.
- **Decisions**:
  1. The UI pages (`views.py`, templates, static assets) take fixes only: bugs, security, keeping existing pages working when the core changes, dependency and test upkeep. No new pages, columns, badges or layout work unless the user asks in the issue. Rules in AGENT_RULES 1.5.
  2. New features ship on the CLI and MCP. A spec's page and dashboard deliverables are skipped, and the PR says so.
  3. The REST API (`api.py`) is not frozen: it is kept for automation and integration, and a feature may add or extend an endpoint where a script or another system would use it. Parity with the CLI is not required. Sessions, CSRF and API-key auth stay, since the API and pages share them.
  4. Nothing is removed: the interface keeps running, and the published package keeps it for anyone who uses it.
- **Next**: likely a read-only status page (who holds which board, custody, power, activity) in place of the full interface, under its own issue; the REST API stays either way.
- **Rejected for now**: removing the interface (the PyPI package may have users of it or of the REST API); continuing feature parity on the pages (cost without a user); freezing the REST API too (it is the integration surface for scripts and other systems, and costs far less than the pages).

## D022: A card write can always be stopped, within the SDWire sudoers rule

- **Date**: 2026-12-14
- **Context**: #71. A `flash_image` onto a failing card hit its fixed 30-minute timeout, reported "SD card left on host for inspection", and stopped renewing the claim, while the root `dd` it had started kept writing until the card was pulled 8 minutes later. In the raw path, `subprocess.run(timeout=)` sent SIGKILL to `sudo`, which can't relay it; in the `.xz`/`.gz` paths, `communicate(timeout=)` killed nothing. There was no stall detection, and `sudo sync` had no timeout. labctl runs unprivileged, and the documented rule (#47, `scripts/check-sdwire-sudo.sh`) allows only `mount umount dd sync partprobe parted blkid` through sudo: no `sudo kill`, no `sudo timeout`, and the unprivileged process can't signal a root `dd`.
- **What was verified** (sudo 1.9.15p5 man page on the lab host; sudo's source at github.com/sudo-project/sudo; kill(2)):
  1. kill(2): an unprivileged sender needs its real or effective uid to equal the target's real or saved set-user-ID. sudo is setuid root: it keeps the caller's real uid (`sudo.c` records `getuid()` as the user's uid; the only `setresuid` is in `exec_setup()`, run in the forked child before it execs the command). So the caller may signal the main sudo process, but not the root command.
  2. sudo(8) "Signal handling": "When the command is run as a child of the sudo process, sudo will relay signals it receives to the command." SIGKILL and SIGSTOP can't be relayed. SIGINT and SIGQUIT are relayed only when sent by a user process (true here). The source (`exec_nopty.c`, `exec_pty.c` and `exec_monitor.c`) filters only signals sent by the command itself or its process group, never by sender uid.
  3. sudo(8) "Process model": the main sudo process "waits until the command has completed" and then exits; "EXIT VALUE": if the command died from a signal, sudo sends itself the same signal. So reaping sudo means dd has exited, as long as nobody SIGKILLs sudo.
  4. The exception: "if the policy plugin does not define a close function, sudo will execute the command directly instead of calling fork(2) first". sudoers defines one when I/O logging, a pty, an SELinux role, a command timeout, or `pam_session`/`pam_setcred` is in effect. Those PAM options are on by default where PAM is used, as on the lab host. Without them, the spawned process is `dd` itself, running as root, and labctl may not signal it.
  5. GNU dd catches SIGINT and SIGUSR1, not SIGTERM. A default-action fatal signal is promoted to SIGKILL by the kernel, so dd dies as soon as its current write returns, even when that write is uninterruptible. Nothing can end it sooner: #71's card took about 31 s per write command.
- **Decisions**:
  1. **labctl owns dd's input.** labctl reads the image itself, raw images too, and runs `xz`/`gzip` as its own unprivileged children. It feeds `sudo -n dd of=<card> bs=4M iflag=fullblock oflag=sync conv=fsync status=progress` through a pipe in a single-threaded poll loop. Closing the pipe ends dd once it has read what is left in it (up to the pipe's 64 KiB, written as one more short block), with no signal at all, which also covers the direct-exec case (verified point 4). Root never opens a host path any more: dd gets no `if=`.
  2. **The stop**: SIGKILL the decompressor (labctl's own child), close dd's input, send SIGTERM to the `sudo` process (relayed to dd), and send it again every 5 s. Then wait up to `KILL_GRACE_SECONDS` (60) while draining dd's stderr, so dd can't block on a full pipe. labctl **never** sends SIGKILL to sudo: that would orphan dd and lose the only process that reports dd's exit. Signals go only to labctl's own unreaped children (`Popen.send_signal`), so pid reuse can't redirect them.
  3. **Confirmed stopped** means the sudo process has been reaped **and** no process named `dd` with `of=<card>` is left in /proc. /proc's `comm` and `cmdline` are world-readable unless /proc is mounted with `hidepid`, and they are only read, never signalled. Otherwise the result is "could not be confirmed stopped ...: the card may still be being written; don't switch or pull it", and never "left on host for inspection".
  4. **A writer that can't be confirmed stopped** is handed to a background reaper. The reaper keeps draining dd's output, sends SIGTERM again every 30 s, reaps the processes, and marks the card busy (by SDWire serial and block device) until the writer exits. While the card is busy, `switch_to_dut`, `switch_to_host`, flashing, file updates and the reads that mount or probe a card already on the host (`host_mount`, `get_disk_info`) refuse it with `CardBusyError`, as they do for any `dd of=<card>` found in /proc (an orphan from a crashed labctl, say).
  5. **Stall detection**: progress is dd's `status=progress` byte count (sent through sudo on stderr; `/proc/<pid>/io` of a root process is not readable) or bytes dd takes from the pipe. With `oflag=sync`, dd's count advances only when the card has taken a block; the pipe intake runs ahead of it by at most one block plus the pipe's 64 KiB, then stops while dd is stuck in a write, so a stuck card still shows no progress. Messages report only dd's own count ("dd has exited after N bytes"), or say dd reported none. The write stops after `stall_timeout` seconds (default 90) with no progress; the message names the decompressor when it was the one producing nothing. The overall bound defaults to 600 s plus 1 s per MiB of image (8 s per MiB of a `.xz`/`.gz` file, which is assumed to expand 8 times), never less than the old fixed 1800 s (sparse images expand far more than 8 times; a dead card is the stall check's to catch), and can be passed in: CLI `--timeout`/`--stall-timeout`, MCP `timeout`/`stall_timeout`. REST has no flash endpoint, and the pages are frozen (D021).
  6. **`sync`**: dropped after `dd`, because `oflag=sync` puts each block on the card before its write returns and `conv=fsync` flushes at the end, before dd exits. Kept after file updates (`update_files`, also used for `flash_image`'s post-flash copies and `boot_test`'s deploy), because there `umount`'s failure is ignored, which makes `sync` the flush that counts. The `umount` before it (it flushes the partition and can block just as long) and the `sync` are both bounded by the same stop (`run_root_bounded`: SIGTERM to sudo, never SIGKILL) at `SYNC_TIMEOUT_SECONDS` (120) plus 1 s per MiB copied (`flush_timeout`, the flash bound's slowest rate: umount flushes a large update) each; a `sync`/`umount` only adds itself to the card's in-process busy marks (two reads of one card may unmount at once), where a `dd` reserves the card exclusively; if either can't be confirmed stopped, the card is busy as in 4, and `boot_test`'s deploy keeps that state (`CardWriteError`) so the claim is held too. `mount` is not bounded yet: a stuck one shows up as a call that hangs (with the claim renewed), not as a write that goes on after labctl has reported; it is left for a follow-up. The rule needs no change: `sync` stays in use. An unprivileged `sync -f <mountpoint>` before `umount` would avoid root and the global flush, but it would drop `sync` from the documented rule, which is a separate change.
  7. **Claims**: the keepalive keeps renewing until the writer has exited. On MCP, `flash_image`, `sdwire_update` and `boot_test` (its deploy) return at once with the "could not be confirmed stopped" error; a thread then holds the keepalive until the writer exits and stops it, never releasing the claim. On the CLI, `sdwire flash` and `sdwire update` now run a keepalive (as `sdwire cat`/`hash` and `boot-test` do), and they and `boot-test` print the error and wait in the foreground until the writer exits (Ctrl-C stops waiting and says the card may still be being written). A caller without a claim is told that nothing reserves the board. labctl never creates a claim (as in #2).
  8. **Ctrl-C and other exceptions** stop the writer in the same way (also `run_root_bounded`'s `sync`/`umount`). KeyboardInterrupt is then re-raised, so activity records it as "interrupted", and it carries the result as `card_write_error`, which the CLI prints. Any other exception becomes a `CardWriteError` (`failed`).
  9. `sudo -n` (no password prompt), and both processes start in a new session: with no controlling terminal, sudo allocates no pty, and a Ctrl-C at the terminal reaches only labctl. The documented NOPASSWD rule was already required for MCP and services; a CLI user who relied on sudo's password prompt during `sdwire flash` now needs the rule too.
- **Also**: labctl reads the image file itself, so it must be a regular file (a FIFO would block the loop) that the labctl user can read; an image readable only by root no longer flashes from the CLI. When sudo refuses dd (no NOPASSWD rule) the error says nothing was written.
- **Also (review)**: the card is marked busy in this process from the moment the writer (or a bounded `sync`/`umount`) is spawned until it is confirmed gone, not only after an unconfirmed stop; `mount` runs as `sudo -n` too (a mount made with a typed password could not be unmounted by the terminal-less `sudo -n umount`); SIGTERM and SIGHUP to the CLI during `sdwire flash`/`update` raise KeyboardInterrupt, so the writer (in its own session, out of the terminal's reach) is stopped as for Ctrl-C; a refusal because another write is running (`busy`) says nothing of the call was written. Round 3: the in-process busy check and mark are one step under the lock (`_reserve`), so two calls can't both start on one card; after any cut-short card write (a stopped `umount` may leave the partition mounted), `flash_image`, `sdwire flash` and `boot_test`'s deploy leave the card on the host instead of switching it back; SIGTERM/SIGHUP handling covers the CLI's flash write, its post-flash copies and `sdwire update`. After `/code-review`: the reads (`ls`, `cat`, `hash`, CLI and MCP) also leave the card on the host after a cut-short umount (MCP error `card_left_on_host`); `boot-test`'s deploy gets the same signal handling. Second `/code-review`: the flush bound scales with the bytes copied; overlapping unmounts of one card both run; CLI reads handle Ctrl-C during the umount; a cut-short umount no longer hides the body's error; dd failures read "Flash failed (dd: ...)"; `bytes_written` is dd's count (the expanded image for `.xz`/`.gz`); `_finish` reads dd's progress before a reaper starts. Third `/code-review`: the bound keeps the old 1800 s as its floor; SIGHUP sends the CLI's output to /dev/null (so EIO on the closed terminal can't end it) and doesn't end the wait for an unconfirmed writer; `card_on_host` doesn't probe a busy card with `dd if=` (it is on the host; the read is then refused). Its remaining findings: the media and filesystem probes (`dd if=`) and the post-flash `partprobe` (now `sudo -n`) run through `run_root_bounded` (no SIGKILL to sudo; a probe marks the card busy only if it can't be confirmed stopped, so it never makes a concurrent check think a write is running); a `umount` that exits non-zero raises `CardWriteError` (the partition is still mounted, so the card stays on the host); `switch_to_dut` and flashing are refused while a partition of the card is mounted at a labctl mount point in /proc/self/mounts, which covers an unmount that didn't finish in another labctl process (a stuck global `sync` there stays invisible: it names no device); a refusal for a busy card says the card wasn't switched; MCP `sdwire_update` says the card stays on the host after a stopped `umount`/`sync`; the write's busy mark is taken inside its `try`, so an interrupt can't leave it behind. Fourth `/code-review`: the mounted-partition refusal is not a running writer (`writer_stopped` True, so nobody waits on a stale mount and renews a claim for ever; it says to unmount it); an unconfirmed filesystem probe marks the whole disk (the key busy checks look up), not the partition; `sdwire ls` (CLI and MCP) renews the caller's claim like `cat` and `hash`. Fifth `/code-review`: "nothing was written" only after one of sudo's refusal messages (a sudo warning such as an unresolvable host name still runs dd); the flush bound counts the file `copy2` actually wrote (a copy into a directory); flash, update and `boot_test`'s deploy check for a write still on the card before powering the board off, so a refusal changes nothing. Sixth `/code-review`: that check also covers a partition labctl left mounted; a sync/umount within its bound is a transient hold that blocks switches and writes but not another read's mount (reads of one card may overlap), and becomes lasting once it can't be confirmed stopped. Seventh `/code-review`: the services run with `PrivateTmp=yes` (their own mount namespace), so a mount left by the MCP service isn't in the CLI's `/proc/self/mounts`; the mounted check reads the mount table of every process whose command line names labctl (any user may read another process's `cmdline` and `mounts`), and the refusal says how to unmount it in that namespace (`nsenter -t <pid> -m umount`, which is outside the sudo rule and is for a person to run, or restart the service). Eighth `/code-review`: a second interrupt while `run_root_bounded` waits for a stop keeps the report (the reaper takes over and the interrupt carries `card_write_error`, as in `_finish`); a read holds the card for as long as its partition is mounted (`reserve_shared`: checked and taken in one step, shared with other reads, refused by and refusing a writer), so a mount and a write can't both start.
- **Limits**: a write stuck in the kernel can't be ended sooner than its I/O returns, by anything short of pulling the card. With `bs=4M` and `oflag=sync`, one `write()` is many device commands (about 35 at a USB reader's ~120 KiB each); on a card like #71's (about 31 s per failing command) that is many minutes, so on such a card the expected result is "could not be confirmed stopped" after the 60 s grace, with the reaper and the kept claim doing the rest, not "was stopped". A smaller block size would shorten that window at some cost in throughput; it is left at 4 MiB. labctl then says so and keeps the claim. When the MCP server process itself exits (end of a stdio session), the renewal ends with it; the busy check through /proc still refuses the card to later labctl processes while `dd` runs. If /proc is mounted with `hidepid`, that check can't see root's dd, and only sudo's exit confirms the stop.
- **Rejected**: adding `kill` or `timeout` to the sudoers rule (it would widen root access, and it isn't needed); SIGKILL to sudo (orphans dd, the original bug); polling `/proc/<pid>/io` (unreadable for a root process); keeping the MCP call blocked until dd exits (a stuck write can last until the card is pulled, and the caller needs the answer and the claim, not a hung call).

## D023: MCP text arguments are plain `str`; booleans are strict

- **Date**: 2026-12-15
- **Context**: #114, #115, #116. #86 fixed both problems for its own arguments (D018 decisions 4 and 9); older tools still had them. The MCP SDK JSON-parses a string sent for any argument not typed exactly `str`, so `release_sbc(summary="null")` lost the summary and `'{"BootOrder": "0001"}'` was refused. Pydantic's default booleans read `"yes"`, `"on"` and `1` as true, also for `force` and `reboot`.
- **Decisions**:
  1. **Every MCP text argument is exactly `str`** (`Annotated[str, ...]` counts), identifiers and patterns included, not only free text: one rule is easier to keep and to test. An optional one defaults to `""`, meaning not given; the tool turns it into None where the layer below stores or tests None.
  2. **Where `""` already meant something of its own, it still does**: `update_sbc`'s `project` and `description` (`""` clears them) and `serial_send`'s `data_hex` (`""` sends no bytes, while an empty call sends a newline). These use `_TextOrOmittedArg`: still exactly `str`, None when left out, with no default in the published schema.
  3. **Every MCP boolean is `StrictBool`**: JSON `true`/`false` only. The SDK's pre-parse leaves the strings `"true"`/`"false"` alone, so they are refused too. Where leaving it out has a third meaning it is `Optional[StrictBool]` (`update_sbc`'s `custody_ack_required`, `serial_send`'s `newline`), and null means left out.
  4. **A test enforces it**: `tests/integration/test_mcp_strict_args.py` reads every registered tool's argument types as the SDK does, and allows known types only, so a new kind of argument fails until it is considered.
  5. **Claim text with no UTF-8 form is refused** (`invalid_claim_text`, with `field`) for `reason` and `agent_name`, on claims, release requests and force releases, by #86's check, in the manager and so on every surface. `custody_id` already refused it (`invalid_custody_id`), and `context` is stored as ASCII-escaped JSON, so it never crashed and is left alone.
- **Cost**: a client that sends `null` for an optional text, or a string or number for a boolean, now gets the SDK's validation error naming the argument, and the tool doesn't run. D018 accepted the same for `record_change`.
- **Not covered**: numbers are still lax (`"5"` is accepted for an integer).

## D024: Kasa calls are bounded, and a switch that may have happened isn't repeated blindly

- **Date**: 2026-12-15
- **Context**: #104. Inside an event loop the call's timeout fired, but the caller still waited for the slow attempt, threw its result away and ran it again; without one there was no overall limit. A switch could happen twice, or be reported as failed when it had worked.
- **Decisions**:
  1. **Each attempt is bounded itself** (`labctl.power.bounded.run_bounded`): the coroutine runs under `asyncio.wait_for` on a thread and event loop of its own, whether or not the caller is in a loop. Its limit is 8 s (the controller's `timeout`, 5 s, plus 3 s to connect). Cancelling it disconnects the device (1 s at most).
  2. **The caller returns on time whatever the attempt does.** It waits 2 s past the limit for cleanup. An attempt stuck in blocking code is left on its daemon thread, which ends when the blocking call returns; it isn't repeated, can't send a switch command later, and at most 3 are left per device before calls to it are refused. python-kasa blocks only to look up a host name, on an asyncio executor thread that lasts as long as the resolver's timeout, and that Python waits for at exit; plugs given by IP address never do.
  3. **A whole call takes at most 18 s** (`KASA_CALL_SECONDS`): the wait for the per-host lock, every attempt and the 2 s pauses. An attempt that wouldn't fit is shortened (2 s at least) or not made. A switch waiting for the lock cancels the read that holds it, which starts again afterwards within its own 18 s: otherwise a page's slow read could use up the time of a cycle's "on" and leave the board off. A switch still waits for another switch, so on a slow strip cycling two outlets at once can fail that way; the error says that the board was switched off. A state read waits for the lock to the end of its 18 s, to use the answer of the call ahead. A power cycle is two calls and its delay: 39 s at the default 3 s. REST reads the state after it: 57 s. Both are under the 60 s that MCP clients and HTTP proxies commonly allow; labctl's own servers set no limit. Not included: a longer cycle delay, pre_power relays, and MCP's wait for another hardware tool to finish.
  4. **Reads are retried** (state: 3 attempts, `read_power`: 2, time permitting). A state read that timed out is remembered for 30 s (or until a switch or `read_power` reaches the device), so a page asking for each outlet of a dead strip waits once, also when it alternates between two dead strips. Only if an attempt had its full 8 s: one shortened by a wait for the lock may just have been too short for a slow strip. Different dead strips still add up.
  5. **On and off: retried until the command is sent, then only after reading the outlet.** If the answer was lost to a quick error, the next attempt reads the outlet and sends again only if it isn't in the wanted state. After a timeout nothing is sent again, though that would be idempotent: the device may still be working on the first command, and there is no time for both a second try and an honest report. The outlet is read: in the wanted state, the call succeeded; otherwise it raises `PowerOutcomeUnknownError` with the state read. A failure before sending says that nothing was sent. python-kasa's own resending (a request goes out up to 4 times) is turned off for the switch command, and left on for reads.
  6. **A cycle is never repeated**; the error says how far it got. If the off step's outcome is unknown the cycle stops there: switching on could race a late off.
  7. **The power poller makes one attempt per read** on devices read with `read_power()`, since it reads again anyway: after 2 s, then (two failures in a row) every 30 s. On an open session, an outlet whose query times out (10 s) loses the session. It used to go first after every reconnect, so the others were never read; now an outlet that lost the session goes after every other one due (until it is 30 s overdue and the session has given a reading), and after two losses in a row it waits 30 s, doubling up to 10 min; when every outlet fails (not counting those that can't be read anyway, such as one the strip doesn't have), the device is at fault and none waits. Any reading resets the reopening backoff. The cost: an outlet that failed for long, watched or not, may be read again only minutes after it recovers. Devices have a task each, so a slow strip doesn't delay another's samples, except that devices read with `read_power()` share 4 threads: with four slow ones, a fifth waits for one of them, at most 18 s.
- **Rejected**: `asyncio.run` in the caller's own thread when there is no loop (closing the loop can block on an executor thread, so the bound wouldn't hold); repeating a timed-out switch; assuming success or failure without reading.
