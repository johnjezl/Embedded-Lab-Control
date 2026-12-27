# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/).

## [Unreleased]

**Upgrading**: the database migrates itself to schema v19 (v15 adds
`claims.hold`; v16 adds the custody columns `claims.custody_id`,
`release_summary`, `release_functional_state`, `release_functional`,
`release_fingerprint` and `release_observed`, three indexes, and a
backfill of `custody_id` for existing claims; v17 adds the
`power_samples`, `power_watches` and `power_poller` tables; v18 adds the
`custody_changes` table and `sbcs.custody_ack_required`, off on every
existing board; v19 adds the `outlet_switches` table) on first use. After that an
older labctl refuses the database, so rolling back means restoring a
backup taken before the upgrade. Upgrade and restart every labctl that
shares it together (CLI, web, MCP services), and reconnect stdio MCP
agents.

### Added

- Boot tests in the background, polled run by run (#137 item 4, D030; no
  schema change):
  - MCP `boot_test(background=true)` returns a `test_id` at once;
    `boot_test_status` gives the runs made so far and can wait up to 60 s
    for the next; `boot_test_stop` ends the test before its next power
    cycle.
  - A `boot_test` no longer keeps other boards' MCP calls waiting for its
    whole length: it holds the server's hardware lock only to deploy and
    power-cycle.
  - **Changed**: while one runs, other calls of that server on its board,
    or one sharing its hardware, are refused with
    `board_busy` instead of waiting, and so is `release_sbc`.
  - With an output directory (MCP and CLI), each run adds a line to
    `results.jsonl` there.
- Console capture straight to a file, across power cycles (#133, D029; no
  schema change):
  - MCP `serial_capture_start` writes a board's console to a file in
    `mcp.allowed_write_paths` in the background until
    `serial_capture_stop`; `serial_capture_status` reports it. It keeps the
    claim alive, connects again if the console drops (listed in `gaps`),
    and ends at `max_minutes` (default 120) or when the claim is lost.
  - `serial_capture`, `serial_send` and `boot_test` share the connection of
    a running capture in the same server.
- `boot_test` (MCP and CLI) opens the console before the power-off (#133):
  - The first second after power-on is no longer lost, and output from
    before the off-time, such as an old prompt, can't pass a run. Boot
    times keep their zero point, 1 s after power-on.
  - Run files are written as output arrives. A lost console connection is
    made again and reported on the run's line; it used to end the run.
- A serial port another program holds is an error (#133), for a boot test's
  run, `serial_capture`, `serial_send` and `labctl serial capture`/`send`.
  ser2net's "Port already in use" was taken for the board's output, and
  `serial_send` reported bytes as sent that were dropped.
- Long MCP calls are no longer dropped as idle, and idle timeouts can be
  set and are documented (#134, D028; no schema change):
  - Every tool call reports progress each 15 s to a client that asks for
    it, also while it waits for the hardware lock; `boot_test` says how
    many runs are done. The interruption reported in #134 was Claude
    Code's limit on a silent call (30 min on stdio, 5 min over HTTP).
  - `claim_sbc(hold="session", idle_timeout_minutes=N)` sets one claim's
    idle timeout, up to `claims.max_duration_minutes`.
  - An expired claim's message names the timeout that ended it.
  - New setting `mcp.http_session_idle_minutes` (1440): labctl no longer
    inherits the MCP SDK's 30 minutes, after which an idle HTTP client had
    to connect again.
  - `docs/MCP_SERVER.md` lists every idle timeout.
- `boot_test` can stop at the first failed run (#128; no schema change):
  MCP `stop_on_failure` (default false), CLI `boot-test --stop-on-failure`
  (exit 1 if a run failed). No further run starts and the board's power isn't touched
  again, so an OS it fell back to isn't cut off. The result says
  `stopped_early: true` (`false` if the last run failed), how many runs
  were attempted, how the board was left, and the end of the failed run's
  console output.
- MCP servers left on an old build after an update are noticed, listed and
  reported (#138, D026; no schema change):
  - A running `labctl mcp` server notices when labctl is reinstalled, and
    every tool result then carries `server_outdated` with the claim
    notices: reconnect (stdio) or have the service restarted (HTTP). It
    refuses nothing. Servers run from a source tree never show it.
  - `labctl mcp ps [--json]` lists the running servers with their build
    (`current`, `old`, `source`, `unknown`), session and claims.
    `--stop-stale` stops the caller's own old stdio servers with SIGTERM,
    after confirmation.
  - `scripts/update.sh` ends with a count of servers on an older build.
    The `labctl-mcp` unit gets `RuntimeDirectory=labctl-mcp`, where the
    service records its build; update.sh installs it.
  - Servers already running at the upgrade have no record and don't show
    the notice: reconnect those sessions once by hand.
- A power-on waits out the outlet's cycle delay since its last power-off
  (#141, D027). The delay `power cycle` waits between off and on (the
  largest stored delay of the boards on the outlet, 3 s for one without)
  now also holds between a separate `power off` and `power on`, on every
  surface: CLI `power on` and `power-all on`, MCP `power_on` and
  `flash_image`'s power-on, REST and the web UI. The result says how long
  it waited, and so does the activity stream (`wait_seconds`,
  `delay_seconds`, `delay_source`). Every power-off (cycles, recovery,
  `power-all`, the one before an SD card switch, and one that failed or
  timed out, since it may have switched) is stored per outlet in the
  database (schema v19, `outlet_switches`), so the wait survives a
  restart and holds across processes; a cycle's off also stores its
  delay, so a power-on meanwhile waits for the cycle's whole off-time. To
  skip it: `labctl power on
  --no-wait [--reason TEXT]`, MCP `power_on(no_wait=true, reason=...)`
  and REST `{"action": "on", "no_wait": true, "reason": ...}`; MCP and
  REST refuse `no_wait` without a reason. The event records
  `wait_skipped_seconds` and `no_wait_reason`. After a wait, every
  surface checks the claim and the plug again before switching (#143).
- Development code doesn't migrate a database unless allowed (#112, D020):
  labctl run from a source tree (`PYTHONPATH=src`, an editable install)
  refuses to upgrade an existing database's schema (or create it in an
  existing file) unless the database's resolved path is inside a
  directory listed in `LABCTL_ALLOW_DEV_MIGRATION`; its schema is left as
  it was. Installed labctl, new databases and current databases are
  unaffected. The refusal is a plain error on the CLI, `labctl web` and
  the MCP server (whose clients now also see `SchemaTooNewError`'s
  message after "Error executing tool X:", where before they saw only
  that prefix). **Behaviour change for editable installs** (README's
  install from source): to upgrade a database you keep, list its
  directory in the variable or reinstall without `-e`. `scripts/dev-scratch.sh`
  exports the variable as its scratch directory, and the test suite
  allows pytest's temp directory.
- Production safety for agents (#113): docs/AGENT_RULES.md section 1.2
  (never run labctl code outside pytest without a scratch config, never
  use the production database or ports 5000/8080, no labctl MCP tools
  while developing, sub-agent briefs carry the rule word for word),
  linked from CLAUDE.md, the session startup protocol and the golden
  rules. New `scripts/dev-scratch.sh [DIR]` sets up the scratch
  environment in one command: `s="$(scripts/dev-scratch.sh)" && eval
  "$s"` writes a config with its database and files inside DIR and one
  free block of ports in 20000-32767, unsets inherited `LABCTL_*`
  overrides, and exports `LABCTL_CONFIG` (exclusive), a missing
  `LABCTL_SYSTEM_CONFIG`, `LABCTL_DATABASE_PATH` and scratch web/MCP
  ports. Idempotent on an existing DIR; writes nothing outside it.
- Device custody, Phase 3 (#87, D019; no schema change):
  - A custody timeline on the SBC detail page, as a table in the style
    of the status history: every holder within the history labctl keeps,
    newest first (five shown, up to 45 more behind "Show earlier
    holders", then a pointer to `labctl custody --json`), one row each
    with the holder (agent, shortened custody ID), window, how the claim
    ended, what it said (functional) and how many changes it declared,
    and an expandable row under it with the reason, the release
    statement, the state recorded at release, the declared changes and
    the fingerprint; actions labctl recorded outside claims as a thin row
    between holders, and those during a claim in its details; the last fingerprint, naming the release it came from; one history note
    ("nothing recorded since …", "since the board was added on <date>"
    or "history incomplete before <date>", in that precedence); and the note that custody shows only recorded
    activity. Free text past 300 characters collapses behind "Show all".
    With claims disabled it notes that only actions are recorded now.
    Under 900 px each holder is a stacked block with a label per field,
    so nothing scrolls sideways on a phone; long names are cut in the
    middle and wrap.
  - Badges on the dashboard cards and the detail page header: "Not
    functional" (the board's last release statement said `no`), "No
    statement" (its most recent ended claim ended without one: expired, session
    lost or force-released; both can show) and "Ack needed to claim"
    (Phase 2's acknowledgement condition, claims enabled; "Ack needed" in
    the compact dashboard badges, which fit one line of a card), and on the
    dashboard a quiet "Ack required" on boards with
    `custody_ack_required` when none is pending, from one batched lookup,
    `ResourceManager.custody_status`. Phase 2's "Last released not
    functional" section is now an alert under the header that always
    says what is broken (the not-functional state, how the last claim
    ended without a statement, the acknowledgement needed), each line
    linking to its holder.
    Each badge links to its own highlighted holder; long agent names are
    shortened (full name on hover).
  - `ResourceManager.get_custody(..., board_history=True)`: the board's
    history with no caller identity (every claim a holder), and
    `max_holders` (full mode) to build only the newest holders, with
    `holders_omitted` and `actions_before_listed` when some are left out.
  - Full custody blocks (`get_custody`, `labctl custody --json`, the REST
    custody route) gain `actions_by_period`: the same actions as
    `actions_since`, placed in each holder's window or the gaps between.
    Additive; `claim_sbc`'s compact block is unchanged.
- Device custody, Phase 2 (#86, D018; schema v18):
  - Declared changes: MCP `record_change(sbc_name, category, description,
    revert_hint)`, `labctl record-change <sbc> --category CAT
    "description" [--revert-hint T]` and `POST /api/claims/<sbc>/changes`
    record a change on a board you hold (your own claim, found as
    `release_sbc` finds it; categories software, boot, storage, firmware,
    config, hardware, other; 1 KiB texts; at most 100 per claim;
    append-only, kept as long as their claim). Each holder in the custody
    block carries its `changes`: all of them in `get_custody`, `labctl
    custody` and the REST custody route; in `claim_sbc`'s block, within
    its 1.5 KB, texts shortened or counted.
  - Agent guidance (#84 §6) in the MCP server instructions, the
    deploy-and-test skill and the agents guide: change a board as the
    task needs, leave it functional, record each change, release with a
    statement and fingerprint, reuse one `custody_id` across a task's
    sessions, compare the fingerprint.
  - Opt-in acknowledgement per board: `custody_ack_required` (MCP
    `update_sbc`, `labctl edit --custody-ack-required`, REST `PUT
    /api/sbcs/<name>`, the web edit form; `labctl export`/`import`). On
    such a board, a claim after a release that said `functional: no` is
    refused (`nonfunctional_unacknowledged`, with the release and the
    custody block; recorded as `claim_refused`) unless it passes
    `acknowledge_nonfunctional` (`labctl claim
    --acknowledge-nonfunctional`), which the claim's activity row
    records. Off by default: other boards behave as before. The board
    page shows "last released not functional". There is no web
    acknowledgement step, as the web UI has no claim flow.

- Power over a window, part 3 (#94): `labctl power samples <sbc> --since
  10m` (ISO times or a time ago), `labctl power watch <sbc> [--minutes N]
  [--stop]`, and `labctl power measure <sbc> (--seconds N | -- <command>)`,
  which watches the board, runs, and prints the window's energy, passing
  on the command's exit status. REST `GET /api/sbcs/<name>/power/samples`,
  `POST /api/sbcs/<name>/power/watch` and `GET /api/power/latest`. The
  dashboard and board pages show each board's latest watts, refreshed
  every 5 s from the stored readings (never by asking the plug). README
  accuracy notes for wall readings.
- Power over a window, part 2 (#94): the monitor daemon runs a power
  poller that reads every metering plug outlet about every 5 s over one
  open session per strip and keeps the readings for 7 days (schema v17).
  MCP `power_samples(sbc_name, since, until)` returns the energy in
  joules, mean/min/max watts, how much of the window the readings cover
  and its gaps; with no poller running and no readings it is a
  `no_poller` error, not an empty window. MCP `power_watch(sbc_name,
  minutes)` raises one board's outlet to about 3 readings a second for a
  benchmark (recorded in the activity stream, not counted by custody).
  New `power_sampling` config section; `labctl monitor
  --no-power-sampling` (D017).
- Power readings, part 1 (#94): MCP `power_read(sbc_name)`, `labctl
  power read <sbc> [--json]` and `GET /api/sbcs/<name>/power/reading`
  return the watts, volts and amps at a board's plug outlet now, with
  `outlet_on`, `measured_at`, `server_time` (labctl's clock, for
  bracketing a workload) and `outlet_shared_with`. Kasa devices with an
  energy meter (HS300 outlets, KP115, EP25) are supported through a new
  optional `PowerMeter` interface; other plugs report `not_metering`.
  A read costs the strip what a switch does (discovery and a fresh KLAP
  handshake) plus two queries (sysinfo and the outlet's realtime
  reading), not a full device update: on-demand reads are for spot
  checks, not for polling; part 2's poller keeps one session open.
  Read-only: never refused for a claim, no activity recorded, and over
  MCP it skips the server-wide hardware lock (the strip's own lock still
  orders it with switching), so it never waits out another board's
  boot_test (D017). Windowed
  sampling and the dashboard column follow in later parts.
- Session claims (#73): MCP `claim_sbc(..., hold="session")` keeps a
  claim for as long as the MCP session lasts, however far apart its calls
  are. Over stdio the server heartbeats it every 30 s and releases it when
  the session ends (the agent exiting or being killed closes the server's
  stdin); a killed server's session claims expire after the heartbeat
  window. Over HTTP (API keys required) every tool call by its
  user heartbeats it. Without a heartbeat it expires after the new
  `claims.session_timeout_minutes` (default 30). Claiming a board you
  hold switches its hold. `renew_sbc_claim` only heartbeats a session
  claim (it doesn't apply `duration_minutes`). `labctl claims list`,
  `labctl status`, the dashboard and the SBC page show session claims as
  such, and `hold` is in every claim's JSON.
- Claim status and warnings in MCP tool results (#73), as a second
  content block (a JSON object; the tool's own output is unchanged; also
  `claim_notices` in the structured result):
  `claim_status` with `claim_expires_in` for the boards the call was
  about, and `claim_warnings` about a claim of the caller's with under 10
  minutes left, or one that lapsed (expired, force-released, or its
  session ended) in the last 24 hours with nobody having claimed the
  board since: on every call about that board, and once elsewhere.
  `get_claim` shows such a lapse. Callers who never claim see no change.
  REST renewal of a session claim says the duration wasn't applied.
- `sdwire_hash` MCP tool and `labctl sdwire hash` (#78): hash a file on
  an SD card partition, or a byte range of it, on the lab host (sha256,
  sha1, sha512, md5 or crc32), reading it in chunks, so a file of any size
  can be compared without reading it through `sdwire_cat`. Same card
  handling and claim rules as the other read tools; the CLI and MCP both
  keep the caller's claim alive while it runs. `changed` in the result is
  true when the file's size or mtime moved while it was hashed. Over MCP
  it holds the server's hardware lock for the whole hash, as `flash_image`
  does, so other tool calls wait for a large file.
- `offset` / `length` on `sdwire_cat` (`--offset` / `--length` on `labctl
  sdwire cat`) read part of a file (#78). Results also carry `offset` and
  `bytes_read`; `truncated` is now true when the file goes on past what
  was returned. A negative `offset` or `length` is refused before the
  card is switched; an offset past the end of the file is
  `offset_out_of_range`, found once the card is on the host. Over MCP, a
  `length` above 1 MiB needs no matching `max_bytes`, and a text range
  that cuts a UTF-8 character says so. A range of a file that grew since
  it was opened reads up to `length`, not the old end.

- Device custody, Phase 1 (#85, spec #84): what labctl recorded about a
  board since your last claim on it ended. Informative only; it never
  blocks a claim.
  - Claiming reports it: MCP `claim_sbc`, `labctl claim` and `POST
    /api/claims/<sbc>` take an optional `custody_id` (who you are for
    custody, at most 128 characters; it grants no claim rights) and
    return `custody`: `activity_since_your_release`, `baseline`,
    `history_complete`, and with activity the holders since (at most
    5), actions outside their claims, the last fingerprint and a
    `warning` when the last holder left the board broken or ended
    without a statement (expired, force-released, `session-lost`).
  - Release statements: MCP `release_sbc` takes `summary`,
    `functional_state`, `functional` (`yes`/`no`/`unknown`) and
    `fingerprint`; `labctl release` takes `--summary`,
    `--functional-state`, `--functional` and `--fingerprint KEY=VALUE`
    (repeatable); `POST /api/claims/<sbc>/release` takes the same fields
    in its JSON body. labctl adds the state it recorded (`observed`:
    power, relays, SD card position, image flashed, with its sha256 when
    it was an uploaded image flashed as uploaded; nothing is probed).
    A bad statement is refused and nothing is released.
  - The full record: MCP `get_custody`, `labctl custody <sbc> [--json]
    [--since] [--custody-id]` and `GET /api/claims/<sbc>/custody`.
  - Default identity: stdio MCP its session ID; HTTP MCP the session ID
    plus a digest of the connection's mcp-session-id; CLI `cli:<user>`;
    REST `api:<user>`. Your own open claim's `custody_id` wins on every
    surface; MCP also remembers your last `custody_id` per board
    (docs/MCP_SERVER.md, "Custody").
  - Actions on hardware a board shares (an SDWire, serial port or relay
    channel) are recorded on every board that shares it, so they show in
    each board's custody. Boot tests are recorded too, and so is a
    `pre_power` strap a power action drives on a relay channel another
    board is bound to.
  - Only activity recorded through labctl is reported, not SSH to the
    board, direct ser2net connections or work at the bench.
- Community support: GitHub Discussions is the place for questions, ideas
  and lab setups. The README has a "Getting Help" section, the PyPI page
  links to Discussions (`[project.urls]`), and the new-issue page offers a
  bug report form plus links to Discussions and the security policy
  (`.github/ISSUE_TEMPLATE/`).
- Power operations give one structured result, and two cycles of an outlet
  can't overlap (#38, D036; no schema change, no new dependency):
  - CLI, MCP, REST and the web page switch a board's power only through
    `BoardPower` (`labctl/power/board.py`), whose `PowerOutcome` says
    whether it worked, whether the outlet was switched, its state, the
    boards on it, the step that failed and why.
  - A power cycle or recovery is refused, nothing switched, while another
    labctl process (CLI, MCP server, web) has one of the same outlet
    running: `a power cycle of '<board>'s power outlet is already in
    progress`. CLI: exit 1; REST: `429`.
  - The locks are files in `/run/labctl`, which `install-services.sh` and
    `update.sh` now create (`config/tmpfiles.d/labctl.conf`). Without it
    they are in the user's own runtime directory; without that either, a
    cycle goes ahead with a warning.
  - `enter-recovery`/`exit-recovery` say that the board was left powered off
    when the recovery relay itself can't be set after the power-off; only
    the other relays' failures said so. A `recovery_mode` binding that is
    momentary is refused before the power-off, not after it.
  - The 5 s between REST or web cycles of an outlet now also follows a
    failed cycle that switched the outlet, or may have.

### Changed

- **MCP booleans are strict (#116, D023): clients that send strings or
  numbers for them are now refused.** Only JSON `true`/`false` are
  accepted; `"true"`, `"yes"`, `"on"`, `"1"` and `1` get a validation error
  naming the argument, and the tool doesn't run. Before, they were read as
  true, also where they guard a destructive action. Changed:
  `sdwire_to_host` `force`; `sdwire_update` and `flash_image` `reboot` and
  `no_plug_ok`; `sdwire_ls` `recursive`; `power_samples`
  `include_samples`; `serial_send` `newline` (there `null` still means "not
  given"). `claim_sbc` `acknowledge_nonfunctional` and `update_sbc`
  `custody_ack_required` already were.
- **MCP optional text arguments refuse `null`** (#114, D023): leave them
  out or send `""`. For `update_sbc`, `rename`, `ssh_user` and `status`
  given as `""` are now ignored; `project` and `description` given as `""`
  are still cleared. `release_sbc(functional="")` now releases with
  `unknown` (it was refused). Confirmation plans list most optional
  text arguments left out as `""`, not `null` (`serial_send`'s `data_hex`
  is still `null`).
- The web UI pages are frozen (D021): they take fixes only, and new
  features ship on the CLI and MCP. The REST API stays open for automation
  and may gain endpoints. Nothing is removed.
- REST claim responses gain `custody`, release responses `statement` and
  `observed`; `Claim.to_dict` (claims in every surface's JSON) gains
  `custody_id`, `statement` and `observed` (#85).
- `POST /api/claims/<sbc>` and `.../release` read the body as JSON
  whatever its content type. A body that is JSON but not an object is
  now `400`; a form body is still ignored unless it carries a custody or
  statement field, which is `400` with `field: "body"` instead of being
  dropped (#85).
- Claim ends are now stored to the microsecond, and `Claim.lapsed_at` is
  the deadline of an expired claim rather than when the sweep noticed it
  (#85).
- MCP: when the server exits (stdio: the agent going away; HTTP: a
  normal exit or SIGINT) its sessions' open claims end as `session-lost`
  with actor `daemon:mcp`, so the next holder's custody says so. An HTTP
  server stopped with SIGTERM leaves them open, as before: with API keys
  the same user's next call adopts them; without, they hold until they
  expire or `force_release_sbc` (#85).
- `force_release_claim` raises `ClaimNotFoundError` when the claim was
  released meanwhile, instead of releasing nothing silently; deleting an
  actuator records `delete binding` for each binding it removes (#85).
- The CLI's audit context (actor and resource of recorded actions) is
  scoped to one invocation (#85).
- A relay write (actuate, release, press, `pre_power` strap, raw
  `actuator set`) that raises
  instead of returning a result, such as a serial error or Ctrl+C during
  a press's pulse, is now recorded as `error` or `interrupted` (with
  `left_in_state` after a press's assert), so custody counts it (#85).
- `sdwire_cat` limits what one call returns to the new `mcp.max_read_mb`
  (default 4 MiB of content as encoded: `max_bytes` up to 3 MiB with
  text or base64, 2 MiB with hex; a larger `max_bytes` is lowered to
  that, and a `length` over it refused before switching the card), and
  refuses text that JSON-escapes past it with `result_too_large` (#78).
  It keeps the caller's claim alive across the card switch, and
  `truncated` and `size` describe the file as read. Left out,
  `max_bytes` is 1 MiB or that limit, whichever is lower. An I/O error
  from the card reader is now `read_failed` (MCP) / `Error: Read
  failed` (CLI) instead of an unhandled exception. Raising `max_bytes`
  to read an 8 MiB file whole returned one ~11 MB tool result (sent
  twice, as text and structured content), which dropped Claude Code's
  MCP connection until it was reconnected by hand. The limit counts the
  result as sent, escapes included, and `sdwire_cat` no longer has
  structured output, so the result goes out once (its claim notices are
  only the second content block). `size_limit_exceeded` now suggests
  ranges (with base64 for text, which a part can split mid-character) or
  `sdwire_hash`. The CLI has no such limit, and reads only what the file
  holds whatever `--max-bytes` says.
- With `claims.require_claim` on (the strict mode #73 asked for), the
  refusal of a caller whose own claim lapsed (in the last 24 hours) names
  that claim and how it ended, on MCP (with `lapsed_claim`) and REST.
- The `/deploy-and-test` skill claims with `hold="session"` instead of
  sizing a fixed claim (`labctl skill install` updates a copy; #106).

### Fixed

- The HTTPS web server no longer hangs for everyone when one client
  connects and doesn't complete its TLS handshake, as port scanners do
  (D031). The handshake now runs in the connection's own thread and is
  dropped after 10 s. Plain HTTP was not affected.
- The web server drops a client that connects and sends no request, or
  stops partway through the headers, after 30 s of silence (D031), over
  HTTP and HTTPS. It kept a thread and a socket for as long as the client
  stayed.
- A power cycle whose claim is lost during its delay (lapsed, released,
  force-released, or someone else claimed the board) leaves the board off
  and says so, instead of switching it on under the next holder's claim
  (#143, D033). On every path with a cycle: CLI, MCP, REST, the web button,
  the recovery commands, boot tests and the reboot after a card write.
  - CLI: exit code 4. MCP: JSON `"error": "left_off"`
    (`sdwire_update`/`flash_image`: `Error: left_off: ...`). REST: `423`
    with `"error": "left_off"`. The activity event has `left_off`, and
    custody counts it under who left the board off.
  - The caller's own claim is renewed while a cycle has the board off.
  - `sdwire flash` and `sdwire update --reboot` don't reboot a board that
    was lost during the write; nor does the power-on of MCP `flash_image`
    after its wait. A reboot left out this way is recorded and reported as
    `left_off` too: MCP `sdwire_update` and `flash_image` now start with
    `Error: left_off:` there, before the text they had.
- MCP `serial_send` with `capture_until` names the pattern that matched;
  it said `pattern 'None' matched` (#137).
- A serial capture that stops on a pattern no longer cuts off the line it
  matched (#137): when the match comes before the line's end, it goes on
  to the newline, for 0.3 s at most and never past the timeout. This
  covers `serial_capture`, `serial_send` with a capture, `labctl serial
  capture`/`send` and boot tests. The reported time is the time to the
  match, so boot times don't change. Lines that arrived together with the
  match are now counted one by one, and `tail` always keeps the matched
  line, even if that makes the output longer than `tail`. A
  negative `tail` is refused.
- A boot test with an output directory writes a file for every run
  (#137): a run with no console output gets a note that says so and
  whether it timed out, where it had no file before (or kept one from an
  earlier test). For a run that failed with an error (a lost console
  connection), it says that anything the board printed was lost.
- Docs (#137): the two shapes of an MCP tool result and where the claim
  status is in each, `boot_test` results, output files and long tests,
  and the options agents missed.
- Assigning a board the SDWire it already has no longer hides its card
  history (#98): the state recorded at release keeps the card's position
  and the image flashed. Only getting a different SDWire (or one after
  having none) starts anew. The repeated assignment is still recorded;
  assignment rows in the activity log now carry `previous_device_id` and
  `sbc_id` (removals too: `sbc_id`), and
  a repeat's message ends in "(it already had it)". Works on existing
  history, with no schema change.
- An activity row with an unreadable time no longer breaks `get_custody`,
  `labctl custody`, REST custody or a release (#101). It counts as an
  action at an unknown time: `actions_by_period` lists it in a period of
  its own with `time_unknown: true`. The state recorded at release still
  comes from the latest action, with `at` null when its time is unreadable;
  power is `unknown` if a monitor reading differs and may be older or newer.
- A relay driver that fails to close after a good write no longer turns
  the action into a failure (#101): `actuate`, `release`, `press`,
  pre_power straps and `actuator set` report and record success, here and
  on the boards sharing the channel, and update the channel's last state.
  The close error is logged as a warning. A power-on is no longer refused
  for it.
- After an MCP HTTP server restart, an agent's claim is no longer listed
  to it as another holder once it calls `claim_sbc` or `renew_sbc_claim`
  (#101, D025). Two live sessions of one user stay separate.
- Kasa calls have a time limit that holds (#104, D024). An attempt is
  cancelled after 8 s, and a whole call (waiting for the strip, retries
  and pauses included) returns within 18 s, also when the attempt is
  stuck. Before, a slow strip could hold a call, and its lock, for over
  40 s, discard an answer that had arrived, and switch twice.
  - A switch command that timed out is not sent again. labctl reads the
    outlet: in the wanted state, the call succeeded; otherwise the error
    says that the outcome is unknown and what the outlet reads now. REST
    adds `"outcome": "unknown"` and `"state"` to it. Errors name the
    attempts that timed out, after how long, and say when the command was
    never sent.
  - A failed power cycle (or recovery) says how far it got.
  - A switch goes before reads of the same strip: a slow one under way is
    cancelled, and starts again after the switch.
  - `POST /api/sbcs/<name>/power` no longer fails when the switch worked
    and only reading the state afterwards failed (`"state": "unknown"`).
  - A state read that timed out is remembered for 30 s, so the dashboard
    and status overviews wait once for a dead strip, not once per outlet.
  - Outlets that don't answer no longer keep the power poller from
    reading the others on their strip: they are tried less and less often.
- MCP text arguments arrive exactly as sent (#114, D023). The MCP SDK
  parsed text that looked like JSON, so `release_sbc(summary="null")` lost
  the summary and `'{"BootOrder": "0001"}'` was refused. Fixed for
  `release_sbc` (`summary`, `functional_state`, `functional`) and every
  other optional text argument: `claim_sbc`, `get_custody`, `add_sbc`,
  `update_sbc`, `assign_serial_port`, `set_network_address`,
  `add_serial_device`, `actuator_add`, `bind`, `bindings_list`,
  `run_health_check`, `power_samples`, `serial_capture`, `serial_send`,
  `boot_test`, and `confirm_token`.
- MCP `update_sbc` with an unknown `status` names the valid ones instead
  of failing with an internal error.
- Claim text with no UTF-8 form (a lone surrogate) is refused with
  `invalid_claim_text`, naming the field, instead of an internal error or
  a 500 (#115): `reason` and `agent_name` on claims, and the reason of
  release requests and force releases, on MCP, CLI and REST.
- `labctl custody --custody-id` with such text no longer ends in a
  traceback.
- `labctl skill install --force` and `uninstall --force` no longer replace
  or remove a project's own skill that has the same name as labctl's
  (#106; SLM-OS's `deploy-and-test` was once overwritten). labctl now only
  touches its own copy: the bundled skill carries a
  `<!-- labctl-bundled-skill: ... -->` marker line, and the versions shipped
  before it are recognised by hash (line endings aside, including copies
  taken by hand from the repository before `labctl skill install`). A
  pre-marker copy edited by hand now counts as the project's own and must
  be moved aside to install labctl's. The marker carries the skill's
  revision and a hash of the file: an unedited older copy with the marker
  is updated without `--force`; `--force` is needed for labctl's copy
  edited by hand, for a newer copy (from a newer labctl), which an older
  labctl no longer downgrades silently, and, as before, for a copy from
  before the marker. A file that changes between the check and the write
  is left alone. `labctl skill list` shows `current`,
  `older version`, `newer version`, `edited` or `not labctl's` (replacing
  `differs`). To adapt labctl's skill into a project's own, delete the
  marker line.
- A timed-out, stalled or failed `flash_image` / `labctl sdwire flash`
  now stops the card writer (#71, D022). Before, the root `dd` kept
  writing after labctl reported the failure: in #71 it ran until the card
  was pulled, while the result said "SD card left on host for inspection"
  and the claim had stopped being renewed. labctl now feeds `sudo dd`
  through a pipe it owns, for raw images too, and runs `xz`/`gzip`
  itself. On a timeout, a stall, an error or Ctrl-C it kills the
  decompressor, closes dd's input, sends SIGTERM to `sudo` (which
  relays it to dd), and reaps them. No new sudo commands: the #47 rule
  is unchanged.
  - **Stall detection**: the write stops when the card has taken no
    data for 90 s (`--stall-timeout` on the CLI, `stall_timeout` on
    MCP). The overall bound now scales with the image (600 s plus 1 s
    per MiB; 8 s per MiB of a `.xz`/`.gz` file) instead of a fixed 30
    minutes, which stays the least it can be (`--timeout`, `timeout`). A
    closed terminal (SIGHUP) stops the write as Ctrl-C does, but doesn't
    end the wait for one that couldn't be confirmed stopped: the claim
    is still renewed until it has ended.
  - **The messages say what happened to the writer**: `Flash timed out
    after Ns, and was stopped: dd has exited after N bytes ...`, `Flash
    stalled (no progress for Ns), and was stopped: ...`, or, when dd is
    stuck in a write and can't be confirmed to have exited within 60 s,
    `... could not be confirmed stopped (after 60s): the card may still be
    being written; don't switch or pull it`. When sudo refuses dd: `Flash failed (dd: sudo: ...);
    nothing was written to the card`. Whenever the writer is confirmed
    gone, the card is reported as left on the host for inspection; when
    it isn't, the message says not to switch or pull it.
  - **A writer that can't be confirmed stopped** keeps the caller's
    claim renewed until it exits (MCP: in the background, after the
    call returns; CLI: `sdwire flash` waits for it, and Ctrl-C stops
    waiting). The card is refused for switching, flashing and updates
    until then, as is any card with a `dd of=<card>` still running.
    `labctl sdwire flash` now keeps the claim alive while it writes, as
    `sdwire cat`/`hash` do.
  - **`sync`**: none after `dd`, which writes with `oflag=sync` and ends
    with `conv=fsync`. The `umount` and `sync` after file updates
    (`sdwire update`, post-flash copies, `boot_test`'s deploy) each give
    up after 120 s plus 1 s per MiB copied and are stopped the same way
    (if a file operation failed too, both are reported); `sdwire update` and
    `boot-test` then also keep the claim until they have ended. (`mount`
    has no timeout yet.) Reads (`sdwire ls/cat/hash/info`) refuse a
    card that may still be written.
  - Raw images are now read by labctl, not by root `dd` (dd gets no
    `if=`), with `iflag=fullblock`, so piped images are written in full
    4 MiB blocks instead of a pipe's worth at a time. **Behaviour
    change**: `dd`, `sync`, `mount`, `umount` and the post-flash
    `partprobe` run as `sudo -n` (no password prompt; all but `mount`
    also without a terminal), so
    a CLI user who typed a sudo password during `sdwire flash` or
    `sdwire update` now needs the documented NOPASSWD rule (already
    required for MCP and the services); without it the error says
    nothing was written. SIGTERM and SIGHUP (a closed terminal) during
    the card writes of `sdwire flash`/`update` stop them as Ctrl-C does.
    After a write cut short (also a stopped `umount`/`sync`), flashing
    and the `ls`/`cat`/`hash` reads leave the card on the host instead of
    switching it back (MCP reads: error `card_left_on_host`). `boot-test`
    reports what became of the writer on Ctrl-C, SIGTERM or SIGHUP during
    its deploy. An image labctl can't open is an error, not a traceback.
    The media and filesystem probes (`sudo -n dd if=`) and `partprobe`
    are bounded the same way (no SIGKILL to sudo on a timeout). A failed
    `umount` (e.g. target busy) is reported and keeps the card on the
    host. Switching a card to the board, or flashing it, is refused while
    labctl (any process) still has one of its partitions mounted. A card
    another write is still on is refused before the board is powered
    off, so the refusal changes nothing.
    `bytes_written` after a `.xz`/`.gz` flash is what dd wrote (the
    expanded image), no longer the compressed file's size. The image
    must be a regular file the labctl user can read (an image readable
    only by root no longer flashes).
- A release statement whose text can't be encoded as UTF-8 (a lone
  surrogate in `summary`, `functional_state` or a fingerprint key or
  value) is refused naming the field (`invalid_release_statement`,
  nothing released) instead of failing with an internal error (#86).
- The test suite runs in about 2 minutes instead of 40-50 (test-only;
  labctl is unchanged). Every web test left the app's activity-stream
  thread polling its database for the rest of the run; hundreds of them
  ended up using several cores, and are now stopped at teardown. Test
  databases go on tmpfs (`/dev/shm`) when nobody chose a place, since a
  connection per operation fsyncs on every close of a WAL database
  (`TMPDIR` or `--basetemp` still win). Tests run in parallel with
  pytest-xdist (`pytest tests/ -n auto`, now in the `dev` extra and CI).
  The `power measure` tests that send a Ctrl-C while interrupts are held
  off now signal the main thread, as a terminal would single-threaded
  labctl (sent to the process, xdist's threads could take it), and the
  one at the command's start checks the command was stopped, not just
  reaped; expired MCP confirmation tokens have a test of their own.
- The test suite passes with python-kasa 0.13.0, which CI started
  installing on Python 3.11+ (#90). 0.13 reads the protocol's config to
  size IOT update queries (about 2 KiB per request over KLAP); the Kasa
  strip tests' fake protocol had none. Test-only: labctl works with 0.13
  unchanged.
- `sdwire_cat` / `sdwire_hash` and `labctl sdwire cat` / `hash`: a USB
  error (an OSError such as `usb.core.USBError`) while switching the card
  back to the DUT is reported as `cleanup_failed` / "Failed to restore SD
  card to DUT mode" instead of an unhandled error, so the caller learns
  the card is still on the host (#79). The CLI `cat` / `hash` now wait
  for the card to become readable after switching (up to 10 s, warning
  when it doesn't) instead of a fixed 2 s.
- Kasa on Python 3.10: the `kasa` extra now installs `tzdata`. python-kasa
  0.7.7 (the release 3.10 gets) looks up the device's time zone by a
  legacy name such as `PST8PDT`; on hosts whose system time zone database
  no longer has those names (Ubuntu 24.04+ moved them to `tzdata-legacy`,
  as GitHub's runners did), every Kasa call failed with
  `ZoneInfoNotFoundError` (with #76 below, plugs and strips now work
  without it, so `tzdata` only gives the device's clock its real zone).
  `scripts/update.sh` reinstalls with the extra, which brings it; other
  existing 3.10 installs can add it with `pip install tzdata` in labctl's
  environment (`pipx inject embedded-lab-control tzdata`). A missing zone
  that still reaches labctl fails at once with a message saying so,
  instead of after three attempts with a bare `ZoneInfoNotFoundError`.
- Kasa plugs and strips work on a host without data for the device's
  time zone (#76): python-kasa before 0.11 (0.7.7 is what Python 3.10
  gets) failed every refresh of a plug or strip when it couldn't load the
  device's zone. labctl now gives its IOT `Time` module the fallback
  0.11 and later have, taking the device's clock as UTC (labctl never
  reads it), logged once per device and zone. Before, every call failed, and the
  monitor handshook with a strip once per outlet per cycle only to fail.
  A python-kasa that already falls back is left alone.
- The dead-session sweep no longer releases a claim twice when two
  sweeps race.

### Tests

- The power-sampling tests no longer depend on how fast they run (#117):
  `test_web.py`'s `test_samples` failed when its request was handled more
  than about 33 ms late, because the window ends when the endpoint runs.
  It, the `labctl power samples` tests and two unit tests with the same
  pattern now stop labctl's clock (the `clock` fixture) and check exact
  values.

## [0.3.0] - 2026-11-02

Activity stream and timekeeping release: hardware actions, claim
refusals and claim expiry are recorded on every surface with the MCP
agent's name; claim and activity times are stored in UTC, so a DST
change no longer stretches or shortens claims; the `/deploy-and-test`
Claude Code skill ships in the package (`labctl skill install`); and the
install and update scripts report a missing SDWire sudo rule.

**Upgrading from 0.2.x**

- The database migrates itself to schema v14 on first use (v13 adds the
  activity `agent` column; v14 converts claim and activity times to UTC).
  After that, an older labctl refuses the database, so upgrade every
  labctl that shares it (CLI, web, monitor, MCP) together.
- Restart or reconnect (`/mcp`) every stdio MCP agent right after
  upgrading: until then it runs the old code, which writes local times.
  `scripts/update.sh` restarts the services.
- REST: `/api/sbcs/<name>/history` gives `logged_at` as ISO-8601 with
  `Z`; claim and activity times from REST, MCP and NDJSON carry `Z` too.
  Scripts that parsed `YYYY-MM-DD HH:MM:SS` need updating.
- Board status changes found by health checks are no longer activity
  events (status history keeps them), and the monitor's actions appear as
  `daemon:monitor` instead of `cli:labctl`.

### Added

- `scripts/check-sdwire-sudo.sh` (#47): `install-services.sh` and
  `update.sh` now check whether the `labctl` service user and the admin who
  ran them can run the SDWire commands (`dd`, `mount`, `umount`, `sync`,
  `partprobe`, `parted`, `blkid`) through sudo without a password, by
  having sudo run each with `--version` as that user, ignoring a cached
  login (so sudo's own rule matching decides), and print what's missing
  (commands that aren't installed are named as such) and the rule to add,
  with install steps that keep existing rules, run `visudo -c` first, and
  fail if it does. They still don't add it: passwordless root `dd`/`mount`
  is effectively root, so it stays the admin's decision. A rule that
  allows only certain arguments shows as missing, and sudo logs each
  refused probe.

- `labctl skill install / list / uninstall` (#56): the `/deploy-and-test`
  Claude Code skill now ships in the package (so PyPI installs have it)
  and is installed into a project's `.claude/skills/` (or `--user` for
  `~/.claude/skills/`). An installed copy that differs is replaced or
  removed only with `--force`, and only labctl's own skills are ever
  removed. A symlinked `.claude` or `.claude/skills` (dotfiles) is
  followed; below it nothing is written through a symlink. `--with-config`
  writes an example `.claude/deploy-config.json`. The
  skill moved from `skills/deploy-and-test.md` to
  `src/labctl/skills/deploy-and-test/SKILL.md`.

- Claim refusals in the activity stream (#60): a call refused because
  someone else holds the board (or a board sharing its hardware), because
  `claims.require_claim` wants a claim, or because an agent tried an
  operator-only override, is recorded as `claim_refused` with result
  `forbidden`, naming the holder, the reason and what was attempted (MCP
  tool, `labctl` command, HTTP route). Refused claim attempts count too,
  as do refused releases and renewals of someone else's claim
  (`not_claimant`), and `power-all` records each board it skips. Checks that only look
  record nothing. MCP's plan step for destructive tools now runs under the
  caller's attribution, so a refusal there is the caller's.

- Hardware actions in the activity stream, however they were started
  (CLI, MCP, REST, web; #57 part 2): power on/off/cycle, enter/exit
  recovery, SD card switches, image flashes (image name, bytes written),
  SD card file updates (files changed), serial sends (size only, never
  the data) and boot tests (runs, passes; `error` if stopped early).
  They are recorded in the shared code every front end calls, so a new
  path is covered. Boards sharing a plug outlet get the power event too
  (`via` names the board switched). A failure is recorded as `error` with
  the message, and an action cut short (Ctrl+C) as the new `interrupted`
  result. Reads are not recorded. Also recorded now: claim renewals,
  release requests, and removing a board's network address, power plug or
  SDWire assignment.

### Changed

- `labctl claims expire` and the MCP server's claim sweep share one
  helper; `claims expire` now also prunes activity older than 30 days.
- A power cycle refused before anything was switched (a pre-power relay
  that can't be used) is now recorded as an `error` event.
- Activity stream attribution (#57, part 1):
  - The monitor's own actions are recorded as `daemon:monitor` (source
    `daemon`; they appeared as `cli:labctl`), and the MCP server's claim
    sweep as `daemon:mcp` (it appeared as `internal`).
  - Board status changes found by health checks (the monitor and
    `labctl health-check --update`) are no longer activity events: they
    are observations, and status history keeps every transition (web
    `/sbc/<name>/history`). One flapping board had produced most of the
    stream. Editing a board by hand is still recorded.
  - MCP events carry the agent's name (from `claim_sbc agent_name=...`)
    in a new `agent` column (schema v13), shown as `name (session)` and
    filtered with `labctl activity tail/export --agent` or
    `/api/activity?agent=`. It is set only when the agent gave a name (an
    authenticated user's name is already in the session ID).

### Fixed

- Stored timestamps are parsed in one place, `labctl.core.timeutil` (#65):
  `labctl status --fast` (cached power age) and board uptime no longer use
  their own parsers, which on Python 3.10 failed on fractions that aren't
  3 or 6 digits or on `Z` / `+0000` offsets. A malformed status history
  row no longer makes every uptime call fail (500). Status history from
  REST (`/api/sbcs/<name>/history`) now gives `logged_at` as ISO-8601 with
  `Z` (`2026-11-01T12:00:00.000000Z`), like claims and activity; a script
  that parsed the old `YYYY-MM-DD HH:MM:SS` needs updating.

- Claim and activity times were naive local time, so the repeated hour at
  a DST fall-back broke them: a claim made just before the change lasted
  an hour longer, a renewal during the repeated hour could set an earlier
  deadline than before, and activity times were ambiguous (#63). They are
  stored in UTC now (schema v14 converts existing rows, reading the
  repeated hour as daylight time), compared with a UTC clock, given to
  machines with the offset (REST, MCP, NDJSON: `…Z`), and shown to people
  in local time with the zone (`2026-11-01 01:30:00 PST`). Released claims
  are also pruned on time: `released_at` was UTC but the cutoff was local.
  Upgrading: the services restart with the update, but restart or
  reconnect (`/mcp`) every stdio MCP agent right away: until then it runs
  the old code, which still writes local times. From this release an
  older labctl refuses a database a newer one has migrated. Board records,
  status history and image times were always UTC and are still given
  without an offset.

- A claim that ran out was released with no activity event; expiry is now
  recorded as `claim_expired` by `system`, with the claim's ID, including
  claims released by another caller's `claim_sbc`. The release is one
  transaction.
- A status set by hand (`labctl edit`, MCP `update_sbc`, REST, the web
  edit form) now also goes into the board's status history.
- The web `/activity` page put event text into the page unescaped, so an
  agent name, claim reason or SBC name containing markup ran as script in
  the viewer's browser. Every field is now escaped.

### Documentation

- The two assumptions behind safety checks are now stated (#52): the host
  file allowlist relies on `fs.protected_hardlinks=1` (MCP_SERVER known
  limits and deployment checklist), and the SD card mux position is
  inferred from a media probe, not read back, so a concurrent switch by
  another process can be misjudged; claims guard against that between
  labctl users with different identities (MCP_SERVER and README SDWire
  sections).

### Tests

- The suite can't start a real `sudo` (#50). A guard installed when pytest
  starts refuses any subprocess (`subprocess.Popen` and everything built
  on it) or `os.system` whose executable or any command word, including
  words of shell lines and `sh -c` scripts, is `sudo`. A refusal fails the
  test, so the code under test can't catch it and carry on, and one in a
  background thread fails the test at teardown. A test that really needs
  sudo is marked `@pytest.mark.allow_sudo`. CI runners have passwordless
  sudo; the guard found four tests that really ran `sudo sync` through an
  unmocked `update_files`, and they mock it now.

## [0.2.1] - 2026-10-31

Bug-fix and documentation release: `labctl services status` uptime works
whatever zone systemd prints, the PyPI project page lists every feature,
and the test suite is faster and can no longer reach the network.

### Changed

- The README's Features list (the PyPI project page) now covers SDWire SD
  card muxing, USB relay actuators, boot testing and the MCP server.

### Fixed

- `labctl services status` uptime no longer depends on Python recognising
  the zone abbreviation systemctl prints (it gave no uptime for anything
  but UTC/GMT or the process's own zone): systemctl is now asked for UTC,
  and a UTC time is read as UTC rather than as local time (#51).

### Tests

- The suite can no longer reach the network: connections, datagrams and
  name lookups for anything but loopback are refused at once
  (`tests/conftest.py`). Fixture
  devices use LAN addresses, which could be real hardware on a lab network,
  and about 20 tests each waited out a 5 s timeout on them (#49).
- Claim expiry and heartbeat tests (manager and CLI) use a fake clock instead of real sleeps
  (one failed under load), and power-cycle, card-switch and boot settle
  delays are skipped in tests that don't check them. A full local run
  drops from about 15 to 11 minutes (#49).

## [0.2.0] - 2026-10-31

First release on PyPI, as `embedded-lab-control` (the import package and
the CLI are still `labctl`): `pipx install "embedded-lab-control[web,mcp]"`,
adding `kasa`, `sdwire` and `actuators` as needed (see the README for what
each extra enables). Python 3.10-3.13; the `sdwire` extra needs 3.12+, and
Kasa KLAP v2 devices need 3.11+. Everything below the upgrade notes is
the full history since development started; there was no earlier public
release.

**Highlights**

- MCP server on the mcp 2.x SDK, over stdio or HTTP (API-key auth, TLS,
  image uploads), with a two-step confirmation for destructive tools and
  a deny-all allowlist for host file paths.
- Hardware claims enforced on every surface (CLI, REST, web UI, MCP),
  including boards that share a plug outlet, SDWire, console adapter or
  relay channel; long calls keep the caller's claim alive.
- Power control for Tasmota, Kasa (incl. KLAP v2 strips) and Shelly;
  SDWire SD-card multiplexers; USB relay actuators with per-board
  bindings (`pre_power` straps applied on every power-on path); ser2net
  serial access with udev-stable names; health monitoring; activity
  stream.
- Session-based web UI and REST API with optional HTTPS.

**Upgrading from a source install (`labctl` 0.1.0)**

- The distribution was renamed `labctl` → `embedded-lab-control`.
  `scripts/update.sh` and `scripts/install-services.sh` uninstall the old
  distribution first; if you upgrade a venv by hand, run
  `pip uninstall labctl` before installing (both own `labctl/`, and
  removing the old one later would delete the new install's files).
- The database migrates itself to schema v12 on first use.
- `labctl mcp --http PORT` now really binds PORT (it always used 8000):
  the shipped unit's server moves to `127.0.0.1:8080`. Clients wired to
  `:8000` must move. A non-loopback `--host` requires `auth.enabled`;
  HTTP clients then send `Authorization: Bearer <api_key>`.
- MCP host file access is deny-all until `mcp.allowed_read_paths` /
  `mcp.allowed_write_paths` are set (`flash_image`, `sdwire_update`
  copies, `boot_test`); `update.sh` creates `/var/lib/labctl/images` and
  `/var/lib/labctl/output` and prints the snippet to add. The CLI is
  unaffected.
- Destructive MCP tools return a plan and a `confirm_token` first
  (`mcp.confirm_destructive`, `mcp.confirm_exempt`).
- Commands that operate or reconfigure a board another user has claimed
  are refused unless overridden (`--override-claim`, REST
  `"override_claim": true`, operators only on REST/web), and the override
  is logged.
- Removed config keys (`proxy.enabled`, `proxy.log_retention_days`,
  `proxy.idle_timeout`, `health.update_status_on_check`) are ignored
  with a warning. Several commands that used to read a confirmation from
  stdin now need `--yes` without a terminal.
- After updating a host with generated udev rules, run
  `labctl serial udev --install --reload` (rules are now
  `root:dialout 0660`).

**For packagers**: `mcp>=2.2,<3` pulls in `mcp-types` (pinned exactly
by mcp), `httpx2` and `opentelemetry-api`. The sdist includes the tests,
config samples and systemd units, docs and scripts; the wheel carries only
the `labctl` package.

### Added (P2 publish)
- Release workflow (`.github/workflows/release.yml`): pushing a `vX.Y.Z`
  tag runs the CI gates (`ci.yml`, now also callable as a reusable
  workflow), checks the tag matches `labctl.__version__` and that this
  file has the version's section, builds and `twine check`s the sdist
  and wheel once, publishes them to TestPyPI and then, after approval of
  the protected `pypi` environment, to PyPI with trusted publishing (no
  API tokens), and creates the GitHub Release. Running it by hand only
  builds and checks. `docs/RELEASING.md` has the one-time setup, the
  release steps and what to do when a step fails.

### Changed (P2 release prep)
- A command whose optional dependency is missing now says which extra to
  install, in one line, instead of a traceback or `pip install <package>`:
  `labctl web` (and REST) and `labctl user hash-password`/`add`/`verify`
  (werkzeug) → `[web]`, `labctl mcp` → `[mcp]`, Kasa plugs → `[kasa]`,
  SDWire → `[sdwire]`, USB relays → `[actuators]`. Each message gives
  `pip install "embedded-lab-control[<extra>]"` and the `pipx inject`
  equivalent with the extra's version floors for the running Python;
  the same text reaches the CLI, REST and MCP (`labctl/extras.py`).
  Below Python 3.12 the SDWire message says it needs 3.12+ (the extra
  installs nothing there) and gives no install command. Only the extra's
  own package being absent is reported this way: an installed but broken
  or incompatible one gets its own one-line error carrying the real
  ImportError and the versions the extra wants (still an error line,
  not a traceback). A missing Kasa library
  no longer also logs a "Failed to load Kasa credentials" warning, and
  isn't remembered for the life of the process.
- README: install from PyPI with pipx or pip, a table of what each extra
  enables, and Python version notes; the source install and the
  systemd install from a git checkout (`scripts/install-services.sh`)
  are unchanged.
- `docs/HARDWARE_MAP.md` is now a generic guide to mapping USB serial
  adapters (USB paths, `labctl serial discover/add/udev`, assigning
  ports, troubleshooting) with placeholder paths and names.
- `scripts/install-udev.sh` requires the rules file as its argument (it
  defaulted to a repository file that no longer exists) and refuses a
  file with no `SYMLINK` assignment or with a non-comment line that
  isn't a udev rule, such as the message `labctl serial udev` prints
  when no adapters are registered. The README and `HARDWARE_MAP.md` note
  that installing a rules file by hand skips the claim check
  `labctl serial udev --install` makes. `labctl ports -v` with no ports points
  at `labctl serial discover` instead of `discover-usb-serial.sh`.
- The source distribution now includes the tests, `config/` (sample
  config, systemd units, udev mapping example), `docs/`, `scripts/`,
  `skills/`, `CHANGELOG.md` and `SECURITY.md` (`MANIFEST.in`); the wheel
  is unchanged. The test suite passes from an unpacked sdist.
- CI runs on pushes to `main`, on pull requests (so a PR branch is
  tested once, not twice) and by hand (`workflow_dispatch`).

### Removed (P2 release prep)
- This lab's `config/udev/99-lab-serial.rules`,
  `config/udev/port-mapping.yaml` and `config/ser2net/labctl-ser2net.yaml`.
  Rules are generated with `labctl serial udev` and the ser2net config
  with `labctl ser2net generate`; `config/udev/port-mapping.yaml.example`
  (now with placeholder paths and names) remains for the legacy
  `generate-udev-rules.py`.

### Added (#2: long calls keep the caller's claim alive)
- A claim's deadline moved only when a call started, so one long call
  (a 10-run `boot_test`, a long `serial_capture`, flashing a large
  image) could outlast it, and another agent could then claim the board
  and power-cycle it mid-run. MCP `boot_test`, `serial_capture`,
  `sdwire_update` and `flash_image`, and CLI `boot-test`, now heartbeat a
  claim the caller already holds on the board from a background thread
  while they run (every quarter of the claim's current duration, 5-60 s,
  so a renew to a shorter claim is followed). They never claim a board
  for the caller. Each heartbeat is one conditional UPDATE
  (`ResourceManager.heartbeat_held_claim`, which replaces the unused
  `heartbeat_claim`) that never revives a released, expired or
  taken-over claim; `touch_claim` now says whether a row changed. A
  database error is a missed heartbeat (the call goes on) until the
  claim's deadline passes without a successful one, or, for a caller
  holding no claim, until the checks have failed for 60 s in a row; if
  the claim can't be read when the call starts, it runs without
  keepalive (logged). The keepalive follows the claim the call started
  with (its heartbeat matches that claim's id): a claim released and
  taken again, even by the same user, counts as lost.
- Boot tests check again before each run's power cycle and stop once
  someone else claims the board or a board sharing its hardware, the
  caller's claim is lost (released, force-released or expired), or, over
  MCP with `claims.require_claim`, nobody holds it. The check runs
  before the heartbeat, so a refused check extends nothing. A stopped
  test says `STOPPED after N of M runs: <reason>` and reports
  `Result: INCOMPLETE, ...` (or `Result: STOPPED before the first run`,
  noting that the board is left off if the deploy powered it off)
  instead of a pass rate; MCP results start with `Stopped: <reason>` and
  the CLI exits 1. A CLI test started with `--override-claim` isn't
  stopped by the claims it overrode, but is by any claim taken after it
  started.
- `sdwire_update` and `flash_image` with `reboot=true` leave the board
  off, and say why, when the check fails after the card is written:
  `Not power cycled: <reason>` (`Not powered on:`) when the caller's own
  claim was lost, `<board> is left off (not power cycled) because
  '<board>' is now claimed by '<agent>'` when someone else claimed the
  board or a board sharing its hardware.
- `/deploy-and-test` skill: claim after a successful build, sizing the
  claim for the run (for `boot_test`, at least runs × (timeout + cycle
  delay + a few seconds) plus the deploy and a margin); renew it between
  long steps; release it on every path (deploy failure, boot timeout, a
  confirmation not given). Resolves the claims spec's open question on
  the skill.

### Changed (#41: options and config keys that did nothing)
- `serial.base_tcp_port` (and `LABCTL_BASE_TCP_PORT`) now sets where TCP
  port auto-assignment starts (`port assign` without `-t`, MCP, REST, web,
  `import`): one above the highest port in use, and at least the base. It
  must be 1-65535 (anything else keeps 4000, with a warning). The web
  settings page showed it blank (it read `ser2net.base_tcp_port`).
- `ser2net generate` no longer gives every port without a TCP port
  4000. With `--install` each such port is assigned one and saved, as
  `port assign` without `-t` would (one above the highest in use, at
  least `serial.base_tcp_port`; refused past 65535), and the command
  says which, with `port assign`'s claim checks (one shared helper). If
  any such port is on a board another user has claimed, or one sharing
  a claimed board's console device, `--install` refuses and saves and
  writes nothing (leaving the port out would change that board's
  console), listing them; `--override-claim` (new; recorded in the
  activity log) assigns them anyway. Claimed boards whose ports already
  have a TCP port are written as before. Nothing is saved unless the
  config file can be written (checked first), and each save repeats
  `port assign`'s check, so a claim taken meanwhile still refuses; any
  failure after a save lists the TCP ports already saved. A port whose
  save fails is left out and reported; the config is still written and
  the command exits 1.
  Without `--install` nothing is saved: those ports are left out of the
  output and the number each would get is shown (stderr).
- `ser2net generate --install` writes `ser2net.config_file` (default
  `/etc/ser2net.yaml`, unchanged); it always wrote `/etc/ser2net.yaml`.
  The write is atomic when labctl can create files in the directory (a
  temporary file there, given the old file's owner and mode, fsynced and
  renamed over it), and otherwise rewritten in place (e.g. a labctl group
  member, who can write `/etc/ser2net.yaml` but not `/etc`); a symlink on
  the path or a hard-linked file is refused, since it may run as root. The
  permission-denied message names the configured path; when the file is
  really absent from a directory labctl can reach, it says to create it
  with `sudo labctl ser2net generate --install` (and, for
  `/etc/ser2net.yaml`, then rerun `install-services.sh` or `update.sh`
  to make it group-writable); when the path can't be reached, it says so.
  `install-services.sh`, and now `update.sh` (for a file created after the
  install), make only `/etc/ser2net.yaml` group-writable (`root:labctl
  664`; a symlink there is left alone).
- `health.status_retention_days` now prunes status history: the monitor
  deletes older entries at startup and then hourly; `0` keeps all of it.
  Each board's newest entry per status, and the one in effect at the
  cutoff, are always kept, so a board stable for longer than the
  retention keeps its uptime. Schema v12 indexes `status_log(logged_at)`.
  An hourly run is cheap lookups (newest row, rows past the cutoff, all
  rows) and prunes only when one changed since the monitor's last prune.
  Pruning deletes in transactions of at most 5,000 rows, so the first
  prune of a long history doesn't hold the write lock for long.
- Uptime (`GET /api/sbcs/<name>/uptime`): the 24-hour figure starts from
  the status in effect 24 hours ago, so a board up the whole day shows
  100% (it showed 0% with no status change in the window), and times are
  compared in the database's clock (UTC), not local time.
- `claims.require_agent_name` is enforced: MCP `claim_sbc` and
  `POST /api/claims/<sbc>` refuse (`agent_name_required`) a claim that
  would be recorded under a placeholder name: no `agent_name` and no
  authenticated user (or, over MCP stdio, no name given earlier in the
  session). CLI claims are always named (`--name` or `$USER`). A REST
  `agent_name` that isn't a string is a 400.
- MCP over unauthenticated HTTP no longer remembers an `agent_name`
  across calls: the server can't tell its clients apart, so one client's
  name named every other client's claims and releases. It is used for
  the call that gives it; stdio and per-user (authenticated) names are
  still remembered.
- MCP `claim_sbc` defaults `duration_minutes` to
  `claims.default_duration_minutes`, like the CLI and REST (it was 30).
- `post-power` bindings can no longer be created: nothing acts on them
  yet. `bind --phase` no longer offers `post-power`, and labctl
  (`ResourceManager`) refuses `post_power`; MCP `bind` refuses it before
  its claim checks. Bindings
  stored with it before are kept and listed as inactive (`bindings list`
  marks them `*`, `bindings status` says so, MCP output carries
  `sample_phase_note`).
- `ports --all` lists the USB serial devices (`/dev/ttyUSB*`,
  `/dev/ttyACM*`) no `/dev/lab` symlink points at; the flag did nothing.
- `remove`, `sdwire remove`, `serial remove`, `actuator remove` and
  `power-all` ask only on a terminal. Without one they no longer read the
  answer from stdin (a piped `y` used to confirm) and exit 1 asking for
  `--yes`. Declining `actuator remove` now exits 1, like the others (it
  printed "Aborted." and exited 0).
- `install-services.sh` and `update.sh` make the services' database
  writable by the `labctl` group, so group members can write it from the
  CLI without `sudo -u labctl`: a new config puts it in
  `/var/lib/labctl/db` (setgid `2775`; the file, created empty if
  missing, and any `-wal`/`-shm` are `664`; SQLite gives new `-wal`/`-shm`
  files the database's mode). A database configured elsewhere is left
  alone, with a note. `database_path` is compared with the directory
  resolved (a symlinked `/var/lib/labctl` still matches; the database file
  itself is never followed). The labctl home gets group search (`g+x`,
  nothing else) when it belongs to the `labctl` group and lacks it; if
  group members still can't traverse it, the scripts warn. Both scripts
  run the same root-safe step,
  `python -m labctl.core.admin_files shared-db` (new; also new: `create`),
  and a problem there (a symlinked database file, a non-regular `-wal`, a
  config that won't parse) is a warning: the scripts carry on, and
  `update.sh` still restarts the services.
  **Upgrading:** an existing install keeps its database where it is
  (e.g. `/var/lib/labctl/labctl.db`). To share it with the group, as root
  throughout (your account may not see into `/var/lib/labctl`): stop the
  services, move `labctl.db` (and any `labctl.db-wal`/`-shm`) into
  `/var/lib/labctl/db/`, check it arrived (`sudo ls -l
  /var/lib/labctl/db/labctl.db`; if it isn't there, `update.sh` creates a
  new, empty database), set `database_path: /var/lib/labctl/db/labctl.db`
  in `/etc/labctl/config.yaml` and copy it to the service config, run
  `update.sh` (or `install-services.sh`), and start the services. README
  "Moving the database" has the commands.
- REST `POST /api/sbcs/<name>/power` returns 400, not 500, for a
  non-string `action` or a JSON body that isn't an object.

### Removed
- Config keys that were parsed but never acted on: `proxy.enabled`
  (and `LABCTL_PROXY_ENABLED`), `proxy.log_retention_days`,
  `proxy.idle_timeout` and `health.update_status_on_check` (use
  `monitor --no-update`). A config that still sets one loads, with a
  warning that it's ignored.

### Security
- MCP `sdwire_to_host` fails closed (#41): it switches the card only when
  the board's plug reports it off. It used to go ahead when the board had
  no plug or its state couldn't be read; it now refuses, like
  `sdwire_ls`/`cat`/`info`, unless `force=true`. CLI `labctl sdwire host`
  does the same: it refuses a board with no plug or an unreadable or
  unknown plug state unless `--force` (which, as before, skips the power
  check), and so do CLI `sdwire ls`/`cat`/`info` (they refused only a
  plug reporting ON). These now also read a card already on the host in
  place, as the MCP read tools do, and take `--force` to skip the check.
  One check (`labctl.sdwire.power_guard`) serves all of them. The MCP
  read tools' refusal points at `sdwire_to_host(force=true)` for a board
  you've made sure is off.
- A per-board cycle delay stored before `edit --cycle-delay` checked the
  range (e.g. `1e9`, NaN, negative) is refused on every path before
  anything is switched or written (#41): MCP/REST/web cycles, the reboot
  after `sdwire flash`/`update`, `boot-test` and the recovery commands, CLI
  and MCP. Only CLI `power cycle` checked it before; the others slept on
  it. Clear it with `labctl edit <name> --cycle-delay -1`.
- `labctl serial remove` and `labctl serial udev --install` check claims
  (#41). `serial remove` refuses an adapter that a board someone else has
  claimed has a port on, by any path that reaches it (including a port
  assigned by `/dev/ttyUSB0` behind the adapter's link, which isn't linked
  to the registration). `serial udev --install` refuses when the new rules
  would remove or re-point a `/dev/lab/<name>` link such a board uses
  (every link, if the installed rules file can't be read). Both take
  `--override-claim`. `serial remove` asks for confirmation only on a
  terminal; without one it refuses unless `--yes` (see the no-terminal
  entry above). MCP
  `remove_serial_device` refuses an adapter a board someone else has
  claimed has a port on, the same way.
- Writing a board's SD card fails closed when the board has no power plug
  (#41): `sdwire flash`/`update` (CLI) and MCP `sdwire_update`/`flash_image`
  used to switch the card silently; they now refuse unless `--no-plug-ok`
  (MCP `no_plug_ok=true`), which says you've made sure the board is off.
  The flag never skips the power-off of a board with a plug nor excuses a
  failed one. The MCP plans show `will_do.power_off`.
- Under `sudo`, the CLI acts for the user who ran sudo (`SUDO_USER`): its
  claim identity (`cli-<user>@<host>`), agent name and activity-log actor,
  so e.g. `sudo labctl serial udev --install` doesn't turn your own claim
  into someone else's.
- MCP confirmation tokens are bound to the plan they were issued with
  (`will_do`): if it differs at confirmation (e.g. the board's stored cycle
  delay changed), the call is refused and the caller asks for a new plan.
  A claimed board's power-cycling tools return the claim refusal, not a
  plan.
- REST and web-UI power cycles don't overlap: the guard and the 5 s rate
  limit are per plug outlet, so a cycle of an outlet (by any board on it)
  requested while another is running (it blocks for the whole delay) is
  refused with `429`, and `on`/`off` of that outlet meanwhile with `409`.
  The guard covers REST and the web UI in one server process only: power
  operations from the CLI, MCP, `sdwire` reboots or `boot-test` aren't
  seen by it (a lab-wide outlet lock is tracked in #38).
- `labctl edit --cycle-delay` (setting or clearing it) is claim-checked
  against the boards sharing the board's hardware as well, since a stored
  delay is the minimum of every board on the outlet. Other `edit` changes
  still check the board alone.

### Changed
- One cycle-delay rule on every surface (#41): the board's stored delay
  (`labctl edit --cycle-delay`), or 3 s if none is set, is the default
  and the minimum of every power cycle, not only CLI `power cycle` and
  recovery: MCP `power_cycle` (whose `delay` now defaults to it), REST
  `cycle` (likewise; the response adds `delay_seconds`), the web UI's
  power-cycle button, the reboot after `sdwire flash`/`update` and every
  `boot-test` run (CLI and MCP). A smaller requested delay is raised to
  it, so MCP and REST no longer allow less than 3 s on a board without a
  stored delay. Boards sharing a plug outlet are cycled together, so the
  largest of their minimums applies (each board's stored delay, or 3 s
  without one; an out-of-range one on any of them refuses), and the CLI
  warning, MCP results and REST `delay_source` name the board it came
  from. A negative requested delay is an error everywhere (CLI
  `power cycle --delay` used to raise it to the minimum). The `--dry-run` plans of
  `sdwire flash`/`update` and the MCP confirmations of `power_cycle`,
  `enter_/exit_recovery`, `boot_test` and `sdwire_update` (with
  `reboot=true`) show the delay and where it came from
  (`will_do.cycle_delay_seconds`, `cycle_delay_source`).
- Generated udev rules (`labctl serial udev`, and the legacy
  `scripts/generate-udev-rules.py`) make `/dev/lab/*` devices
  `root:dialout 0660`. They were world-writable (`0666`), so any local
  user could open a console or drive a relay. The labctl services are in
  `dialout` and ser2net runs as root; a user who drives relays from the
  CLI must now be in `dialout` (`labctl serial udev --install` says so
  when the user isn't). Installed rules change on the next
  `labctl serial udev --install --reload`.
- `install-services.sh` and `update.sh` make the service copy of the config
  (`/var/lib/labctl/.config/labctl/config.yaml`, which holds the same API
  keys and credentials as `/etc/labctl/config.yaml`) mode `640`; it was
  created world-readable (`644`), so any local user could read the keys
  wherever the labctl home is traversable by others (its mode comes from
  `useradd`'s `HOME_MODE`, `0750` on current Ubuntu/Debian, or from an
  admin: it is `2775` on the reference lab host).
- The install and update scripts (run as root) no longer follow symlinks
  or hard links planted under `/var/lib/labctl` (writable by the `labctl`
  service user) when they seed `/etc/labctl/config.yaml` from the service
  config, create the service config, change its owner and mode, or create
  and re-permission the `images`/`output` directories. These go through
  `labctl.core.admin_files`: no symlink on any path component below the
  (resolved) labctl home, single-link regular files only, descriptor-based
  ownership changes, `O_EXCL` creation, byte-for-byte copies. Previously a
  compromised service could have root hand it `/etc/labctl/config.yaml`,
  or copy an arbitrary root-only file into a config its group can read.
  Remaining by-path root operations there (`chown -R`, `mkdir -p`, the
  drift `cmp` and the allowlist config read) are tracked in #19.
- **MCP over HTTP now authenticates with the web users' API keys (breaking
  for HTTP clients when `auth.enabled` is true).** With auth enabled, every
  request to `labctl mcp --http` needs `Authorization: Bearer <api_key>`
  for a user in `auth.users` (401 otherwise); keys are re-read per request,
  so revoking one needs no restart. Sessions are bound to the user that
  opened them, destructive-tool confirm tokens to the user they were issued
  to, and each user is a separate claimant (one user's claim blocks
  another's mutating calls); claims and audit entries record the user. The
  server refuses to start without auth on a non-loopback `--host` or with
  non-loopback names in `mcp.allowed_hosts` / `allowed_origins` (a proxy
  that forwards `Host: 127.0.0.1` can't be detected: enable auth before
  adding one), with auth enabled but no API key configured, or when a
  config file it should read can't be loaded (a fallback to another file
  or to defaults could drop the authentication the intended config
  enables; this includes `/etc/labctl/config.yaml` being unreadable to a
  user outside the `labctl` group, who must then pass `-c`). A running
  MCP server (either transport) now keeps the configuration it started
  with until restarted; only API keys are re-read, from the same file, per
  request (a broken file refuses every key). Users
  without a string username can't authenticate by API key. New `mcp.allowed_hosts` / `mcp.allowed_origins` accept extra
  `Host` / `Origin` headers (e.g. a reverse proxy's public name) on top of
  the loopback names. See `docs/MCP_SERVER.md` (D012).
- API key lookups (web and MCP) no longer raise on a non-ASCII key in a
  request header, and a non-string `api_key` in the config never matches.
- **Destructive MCP tools now require a two-step confirmation (breaking for
  MCP clients).** The 23 tools annotated destructive (power off/cycle,
  flashing, SD updates, `serial_send`, deletions, actuator/binding verbs,
  recovery, force release) return a plan and a single-use `confirm_token`
  on the first call and act only when called again with the same arguments
  plus that token (120 s expiry, bound to tool and arguments). Configure
  with `mcp.confirm_destructive` (default `true`) and `mcp.confirm_exempt`.
  See `docs/MCP_SERVER.md` (D012).
- **MCP host file access is now allowlisted (breaking).** `flash_image`
  (`image_path`, `post_flash_copies` sources), `sdwire_update` (`copies`
  sources) and `boot_test` (`image`, `output_dir`) only accept absolute host
  paths inside the new `mcp.allowed_read_paths` / `mcp.allowed_write_paths`
  settings. Both default to empty, which denies all host file access over
  MCP. Paths are resolved (symlinks, `..`) before the check and are refused
  before any power or SD-mux change. Checked files and directories are
  opened at check time without following symlinks (`labctl.core.safe_open`)
  and all later I/O uses those handles, so a symlink swapped in after the
  check can't redirect it; raw images are streamed into `sudo dd` instead
  of being opened by root. Image format and copied file names follow the
  path given. The CLI is unaffected. Fresh installs
  get `/var/lib/labctl/images` (read) and `/var/lib/labctl/output` (write);
  `scripts/update.sh` creates those directories on existing hosts and prints
  the config to add (D012).
- Web UI: without a configured `auth.secret_key`, the session-signing key is
  now random per process. It used to fall back to the constant
  `labctl-dev-key` when auth was disabled; because the signed session
  carries the CSRF token, anyone could forge it. Browser sessions now reset
  when the web service restarts unless a key is configured.
- MCP `sdwire_ls` / `sdwire_cat` / `sdwire_info` no longer have side effects.
  A card already switched to the host is read in place and left there
  (host mode is confirmed with a one-sector `sudo dd` read, because the
  reader's reported size lags a switch in either direction); a
  card on the DUT side is switched to the host and back only when the
  board's power plug reports OFF. With no power plug, an unreadable plug, or
  an unknown state they now refuse (`power_unknown`) instead of switching
  the card away from a possibly running board. They are annotated read-only.
  Callers that relied on reading a plug-less SBC's card must switch it
  explicitly with `sdwire_to_host` first.
- Read-only SD card mounts (`sdwire_ls`/`sdwire_cat` and the CLI
  equivalents) no longer replay a dirty filesystem journal, which wrote to
  the card despite `-o ro`: ext2/3/4 mount with `noload`, XFS/F2FS with
  `norecovery`, btrfs with `rescue=nologreplay`.
- MCP `sdwire_to_host` now waits (up to 10 s) until the card is readable on
  the host before returning, and warns if it isn't, so an immediate
  follow-up read doesn't misjudge the mux position.

### Changed (documentation audit)
- README, CLI help, MCP tool descriptions and docs were audited against
  the code and corrected. Users will notice:
  - README examples that failed as written: `labctl power on <sbc>` (not
    `power <sbc> on`), `port assign` with its port type, `monitor` (no
    `--foreground`), `-r` on `claim`/`force-release`/`request-release`.
    The REST table lists the real routes, with the power endpoint's
    `delay`, `override_claim` and status codes (400/409 `switched:
    false`/429/500).
  - Install instructions use the extras from a checkout (`pip install -e
    ".[web,mcp,kasa,sdwire,actuators]"`): the package isn't on PyPI yet.
    The README gives the Python requirements, the config search order
    (a personal `~/.config/labctl/config.yaml` wins over `/etc`), and the
    `labctl serial udev` flow in place of `install-udev.sh`. The SDWire
    sudoers rule adds `parted` and `blkid` and gets its own file.
  - New README sections on relays, bindings and recovery (`pre_power`)
    and on the common flags (`--yes`, `--override-claim`, `--dry-run`).
  - `docs/MCP_SERVER.md` documents the actuator, binding and recovery
    tools; the prompt names are `debug_sbc` and `lab_report`; 24 tools
    need confirmation; every image-upload error is listed.
  - CLI help and MCP tool descriptions say what commands actually do,
    e.g. `sdwire flash`/`update` power the board off and leave it off
    without a reboot; `power on`/`cycle` set the `pre_power` relays of
    boards sharing the outlet too; MCP/REST cycles don't use the board's
    stored cycle delay; `actuator set` points at `labctl bindings
    actuate`; `bind --phase post-power` is stored but not acted on yet.
  - `SECURITY.md` lists the controls and states the web UI's default
    exposure: the shipped unit listens on `0.0.0.0` over HTTP, auth is
    off by default, and CSRF applies only with auth.
  - `config/labctl.yaml.example` lists the environment variables that
    actually override settings, and the `claims`, `proxy`, `health` and
    `database` keys and `mcp.allow_admin_actuator_ops` with their
    defaults.
  - `docs/OPERATIONS.md`: `run_health_check` is `shared-resource` (it
    writes nothing); claim-unchecked commands and aliases are complete.
  - `docs/HARDWARE_MAP.md` is a generic example; `SPEC_actuators.md`,
    `STATUS.md`, `CLAUDE.md` (schema v11) and `IMPLEMENTATION.md` match
    what was built; the `deploy-and-test` skill covers confirmation,
    claims and image upload.

### Fixed
- The SD card is no longer switched to the host while the board may be
  running (bus contention can corrupt the card). `boot-test` with an image
  (CLI and MCP) didn't power the board off at all; `sdwire flash` and
  `sdwire update` (CLI and MCP) powered it off on a best-effort basis and
  carried on when that failed. All of them now refuse, writing nothing,
  when the board can't be switched off. A `boot-test` deploy that fails
  once the board is off hands the card back to the board and says the
  board was left off (it used to be a traceback for errors other than
  RuntimeError).
- `mcp.allow_admin_actuator_ops` turns on only for a YAML boolean `true`.
  It was read with `bool()`, so a quoted `"false"` (or any other string)
  enabled `actuator_add`/`actuator_remove`/`actuator_set` over MCP; any
  non-boolean value now leaves them off, with a warning.
- `labctl edit --cycle-delay` refuses a delay over 86400 seconds, NaN or
  infinity (nothing is written; `-inf` no longer counts as "clear"). The
  stored delay is the default and the floor of `power cycle`, so such a
  value made every later cycle of the board fail, with no `--delay` able
  to get round it; `power cycle` now says how to clear one stored
  earlier.

- `pre_power` relay bindings (e.g. a `recovery_mode` strap) are now set
  before power-on on every path, not just CLI `power on`/`power cycle` and
  the recovery composites (#36). The MCP `power_on`/`power_cycle`/
  `boot_test` tools and the reboot after `sdwire_update`/`flash_image`,
  the web UI and REST power actions, and CLI `power-all on`, `boot-test`
  and the reboot after `sdwire flash`/`update` used to switch power and
  leave the strap however it was last set, so a board could boot in or out
  of recovery depending on which interface turned it on. Boards that share
  the plug outlet have their straps set too, since the outlet powers them
  all (this also applies to `enter-recovery`/`exit-recovery`). A relay
  that can't be opened, or whose channel is busy with another operation,
  now stops these before power is switched (cycles check before powering
  off; a flash or file update with a reboot checks before it powers the
  board off and writes the card): MCP and the CLI say so in one line, the
  REST API answers 409 with `"switched": false` when nothing was switched
  (a failure after power-off stays a 500), the web UI flashes it, after a
  flash or file update the tools report that the power cycle failed and
  why, and `boot-test` records the run as failed. A strap that fails after
  power-off leaves the board off, and the error says so. A power-cycle
  delay over 86400 seconds, or not a number, is now refused before
  power-off: by CLI `power cycle` (also with `--dry-run`, and when the
  board's stored delay is out of range; a delay below the board's minimum
  is still raised to it), and, with negative delays too, by MCP
  `power_cycle` and by the REST API with a 400. It used to switch the
  board off, then fail.
- A relay that labctl can't open no longer crashes `power on`/`power
  cycle` (and the binding verbs and recovery composites) with a
  traceback; nor does an actuator whose driver isn't implemented. The
  error is one `Error:` line, and the board is never powered on without
  its strap. `power cycle`, `enter-recovery` and `exit-recovery` now
  check every relay their pre-power bindings need before powering off,
  so a relay they can't open no longer leaves the board off. A
  permission error says what to do: join the group that owns the device
  (only when that group grants read/write and isn't root's), then start
  a new login and restart any service or MCP client running labctl. `labctl actuator set` and the MCP
  `actuator_set` tool report the same error instead of raising.
- Over stdio, the MCP `list_images` tool said only that uploads need the
  HTTP transport, which read as a dead end. It now lists what a stdio
  session (which runs on the lab host) can do instead, with this server's
  paths: pass an absolute path inside `mcp.allowed_read_paths`, copy the
  image into `mcp.upload_dir` (under a unique temp name, then renamed into place;
  it says whether the session can write there) and use its bare name, or
  upload to the host's HTTP service. The last two are offered only when
  bare names resolve (`upload_dir` inside `allowed_read_paths`). With
  uploads off or `upload_dir` unreadable, a stdio session is still pointed
  at host paths, and the server instructions no longer say files must be
  uploaded over HTTP.
- Kasa strips that only answer KLAP discovery (e.g. HS300 firmware 1.1.2,
  which closed the legacy port 9999) are controlled per outlet again.
  python-kasa types such a device by its family (`IOT.SMARTPLUGSWITCH`)
  as a single plug with no outlets: state reads failed with
  `KeyError: 'relay_state'`, and an on/off for any outlet was sent to the
  strip as a whole, not to that outlet. labctl now reads the sysinfo and
  lets python-kasa pick the class from it, as python-kasa's own `connect`
  does, rebuilding the device on the same connection when discovery
  picked another. A Kasa device that reports no outlets now refuses an
  outlet index above 1 instead of switching the whole device.
- Kasa power control works again with IOT devices whose firmware moved to
  KLAP login version 2 (e.g. HS300 hardware 2.0, firmware 1.1.2): every
  command failed with `AuthenticationError: Device response did not match
  our challenge` even with correct credentials, because python-kasa before
  0.12 always used KLAP v1 for IOT devices. The `kasa` extra now requires
  `python-kasa>=0.12` on Python 3.11+. python-kasa 0.8 and later need
  Python 3.11, so on 3.10 it pins 0.7.7 (it allowed 0.5, which lacks
  APIs labctl uses) and those devices still can't be controlled there.
  When an authentication error persists with credentials configured and
  python-kasa < 0.12, the error message now says so and names the upgrade.
- `labctl mcp --http` waits up to 15 s for a port that is in use before
  starting (seen once on a deploy: the port was still in use ~1 s after
  the old server had exited, cause unknown; the new server's start failed
  and systemd restarted it 10 s later). It probes the addresses uvicorn
  will bind, then lets uvicorn bind as before. `update.sh` also waits,
  for every service, while a unit is `deactivating`, `activating` (as
  while systemd restarts a failed start) or `reloading`, within
  `MCP_START_TIMEOUT` (now measured in seconds), and says when systemd
  had to restart one; it had reported `labctl-mcp` as failed.
- The test suite no longer loads the machine's real config. About 115
  tests loaded config without naming a file, so on a lab host whose user
  can read `/etc/labctl` they used the production config and database; a
  run during the image-upload work migrated a production database to a
  pre-release schema v10 (an `images` table without `file_id`, so uploads
  failed with 500). Schema v11 adds the missing column to such a
  database, so a backup taken in between can be restored safely. Every test, and every process it starts, now gets its own home
  and no system config. New `LABCTL_SYSTEM_CONFIG` environment variable:
  replaces `/etc/labctl/config.yaml` in the config search order.
- REST `DELETE /api/sbcs/<name>` on a claimed board answered `500`; it is
  now `409 "sbc_claimed"` (#21). A non-numeric `duration_minutes` on
  claim or renew answered `500`, now `400`; renew durations are now
  bounded like claims. The web plug form refuses an outlet index below 1
  (index 0 switches every outlet on a Tasmota device).
- REST and web claims used a session ID the next request often didn't
  share (a per-request ID without auth, an API-key prefix with it), so a
  claim made over REST could not always be renewed or released; they now
  use `web:<user>` (`web:anonymous` without auth) and record the user as
  owner. Claims made before the upgrade keep their old ID: release them
  with force-release if needed.
- A command given a config file by name (`-c FILE` or `LABCTL_CONFIG`)
  fails if it doesn't load (YAML error or invalid value) instead of
  running on built-in defaults (commands that don't read the config,
  e.g. `user generate-key` / `hash-password` / `add`, `completion` and
  `--help`, still run). `labctl mcp` handles this itself: over
  HTTP it refuses to start, over stdio it starts with a warning.
  `labctl web` refuses to start if any config file it reads doesn't load
  (e.g. `/etc/labctl/config.yaml` unreadable to a user outside the
  `labctl` group: pass `-c`), since it would otherwise serve without the
  login the intended config enables.
- A config value that is valid YAML but not a valid setting (e.g.
  `timeout_seconds: 10s`, or a list at the top level) is a load error
  (warning; the next file in the search order, or built-in defaults)
  instead of a crash.
- An MCP `boot_test` `output_dir` that is an existing file is reported as
  "not a directory" instead of a possible race.
- A config section header with nothing under it (e.g. `mcp:` followed only
  by commented-out entries) no longer crashes every labctl command; it
  counts as an empty section. A section that isn't a mapping is ignored
  with a warning.
- Boot-test per-run output files (`run_NN.txt`) are written with
  `O_NOFOLLOW` and refused if hard-linked, so a link planted in a shared
  output directory can't redirect the (DUT-controlled) output into another
  file. The default `/var/lib/labctl/output` is now also sticky (`3775`).
  A run file that can't be written no longer fails the whole boot test;
  the summary (also the MCP result) lists every file that wasn't saved.
- `labctl -c FILE mcp` now makes the MCP server use FILE. The server loaded
  its config itself and ignored `-c`, so it read
  `~/.config/labctl/config.yaml` first (for the systemd unit: the service
  user's config, not the `/etc/labctl/config.yaml` the unit names). This
  matters now that the MCP host-file allowlist lives in config. FILE is
  exclusive, as with any explicit path: never another config. The same
  exclusive mode is available as `LABCTL_CONFIG_EXCLUSIVE=1` alongside
  `LABCTL_CONFIG`. (How a running server treats later changes to FILE:
  see Security, MCP over HTTP.)
- MCP claim sweeper (issue #3): a crashed `mcp-stdio` session whose PID was
  reused by another process is now recognised as gone (the process start
  time is compared with the session's epoch), so its claim is released as
  `session-lost` rather than later as `expired`.

### Changed
- Kasa: driver errors (bad outlet, unreachable plug) inside the MCP server
  are reported as such, not as an unrelated asyncio error.
- Power plugs: `labctl plug assign --index` and MCP `assign_power_plug`
  refuse an outlet index below 1 (Tasmota's `Power0` switches every
  relay). Rows saved with such an index (earlier, or by `labctl import`)
  count as sharing every outlet on that address for claim checks.
- MCP `serial_capture` is claim-checked like `serial_send`: it holds the
  board's ser2net session.
- HTTP MCP sessions are labelled `mcp-http` (claims' `session_kind` and
  activity-log actors), not `mcp-stdio`; the dead-session sweep covers both.
- **Package renamed for PyPI**: the distribution is now
  `embedded-lab-control` (`pip install embedded-lab-control`); the import
  package and CLI remain `labctl`. The version is single-sourced from
  `labctl.__version__` (also used by `/api/health` and the web footer, which
  previously hard-coded `0.1.0`). License metadata is now the SPDX
  expression `MIT`, and the LICENSE file ships in the wheel and sdist.
- **MCP server migrated to the mcp 2.x SDK** (`mcp>=2.2,<3`, `MCPServer`
  replaces `FastMCP`). `mcp>=1.0` had started resolving to 2.2, where
  `mcp.server.fastmcp` no longer exists and `labctl mcp` crashed on import.
  Tools, resources and prompts are unchanged. mcp 2.x runs sync tools and
  resources on worker threads; labctl keeps 1.x semantics by serializing tool
  calls and the hardware-touching resources (`lab://power/{sbc}`,
  `lab://health/{sbc}`, `lab://status`) under one lock (D011). The server
  now reports labctl's version in `serverInfo`.
- `scripts/update.sh` and `scripts/install-services.sh` uninstall the old
  `labctl` distribution before installing `embedded-lab-control`, so the
  first upgrade doesn't leave two distributions owning `labctl/` (a later
  `pip uninstall labctl` would otherwise delete the new install).
- The `sdwire` extra only installs on Python ≥ 3.12 (PyPI `sdwire` requires
  it). On 3.10/3.11 SDWire commands report that the package is missing.
- Development: `src/` and `tests/` are now clean under `black`, `isort` and
  `flake8`, which are pinned exactly in the `dev` extra
  (`black==26.5.1`, `isort==9.0.1`, `flake8==7.4.1`). Formatting-only apart
  from removing dead code flagged by flake8 (unused imports/variables).

### Added
- MCP `serial_send` takes `keys` (named keys: ESC, Enter, Tab, Space,
  Backspace (0x08), arrows, Home/End/Insert/Delete/PgUp/PgDn, F1-F12,
  Ctrl-A..Ctrl-Z, in xterm encodings; each key is written 50 ms after
  the previous one, for consoles that time out a lone ESC quickly) and
  `data_hex` (raw bytes, e.g. for firmware whose terminal type wants
  other function-key codes, or 0x7F to erase at a Linux prompt), so
  agents can drive UEFI/U-Boot menus: a raw ESC in `data` is dropped
  before it reaches the server (#33). `newline` defaults to off when
  either is given. Its confirmation now shows the exact bytes it will
  send (`will_do`), and an unknown key or bad hex is refused before a
  token is issued. F11 has been checked on a Jetson's UEFI; the other
  encodings have not been checked on real firmware yet.
- **Image uploads over MCP HTTP** (D014): `PUT /images/<name>` on the MCP
  HTTP port, with the same API key, stores a file in the new
  `mcp.upload_dir` (default empty: off); `flash_image`, `sdwire_update`
  copies and `boot_test` take an uploaded image's bare name. New tools
  `list_images` (with upload instructions) and `delete_image`. Limits:
  bare names, `mcp.max_upload_mb` (8192), 1 GiB kept free, optional
  `?sha256=` check, atomic replace with `?overwrite=1`. Only the uploader
  or an operator may replace or delete an image; uploads and deletions are
  in the activity log. Schema v10 (`images` table).
- **TLS for the MCP HTTP server**: `labctl mcp --http PORT --cert FILE
  --key FILE`, or `mcp.cert_file`/`mcp.key_file`. A non-loopback bind
  without TLS logs a warning. `labctl mcp --check` prints the `tls:` and
  `uploads:` settings.
- Claim enforcement, part 3 (D013): the web UI and REST API refuse to
  operate or reconfigure a board another user has claimed (REST: `409`
  `"sbc_claimed"`; web UI: a page naming the holder), including boards
  sharing its hardware and boards already wired to a port or plug being
  assigned. Operators may override (`"override_claim": true`, or the
  button on the refusal page), recorded as `claim_override`; agents
  (`role: agent`) get `403 "not_operator"`, also for force-release (which
  any REST or web user could do before). `claims.require_claim` applies
  to the REST API. REST claims record the user as owner, so one user is
  one claimant across REST, the web UI and MCP over HTTP. See
  docs/OPERATIONS.md.
- Claim enforcement, part 2 (D013): CLI commands that operate or
  reconfigure a board refuse when another user has claimed it (or a board
  sharing its plug outlet, SDWire, console adapter or relay channel), naming
  the holder, before any confirmation question. `--override-claim` acts
  anyway and is recorded in the activity log as `claim_override`;
  `power-all` skips claimed boards; `import` checks every board before
  changing any; `claim` refuses a board whose shared hardware someone else
  holds. `remove` releases the user's own CLI claim before deleting, and
  `remove --force` is now an alias for `--override-claim` (also logged).
  See docs/OPERATIONS.md for the list. Assigning a serial port a TCP port
  another board's port already uses is now refused (CLI, MCP, web): the
  two would share one ser2net console, reaching a claimed board's console
  through another board.
- Claim enforcement, part 1 (D013): MCP tools that change a board's
  configuration (`update_sbc`, `assign_*`/`remove_*` for ports, plugs and
  addresses, `sdwire_assign`/`unassign`, `bind`/`unbind`) now refuse under
  another user's claim, as do `actuator_set`/`actuator_remove` on channels
  bound to a claimed board. A claim also covers the board's hardware:
  operating a board that shares a plug outlet, SDWire, serial device or
  relay channel with a board someone else claimed is refused, as are
  claiming it and assigning such hardware to another board.
- `auth.users[].role`: `operator` (default) or `agent`. Only operators may
  `force_release_sbc`; agents get `not_operator`.
- `claims.require_claim` (default `false`): MCP calls that change a board
  refuse with `claim_required` unless the caller has claimed it.
- Claims record their authenticated owner (schema v9): the same user's
  other MCP sessions, and the same user after a server restart, count as
  the claimant (use, renew, release). Claiming a board you already hold
  returns `already_claimed` and renews it for the requested duration
  (boards sharing its hardware aren't re-checked).
- `docs/CLAUDE_CODE_AGENTS.md`: connecting Claude Code agents to the HTTP
  MCP server with one labctl user and API key each, so claims keep them
  apart. Covers `claude mcp add` (manual) and a shared `--mcp-config` file
  with the key taken from `LABCTL_API_KEY` at launch (streamlined), agent
  instructions, identity checks and key revocation.
- `SECURITY.md`: how to report vulnerabilities privately, and what's in
  scope. `docs/MCP_SERVER.md` opens its security section with an overview
  of every control (defaults, settings), known limits and a deployment
  checklist; the README links them.
- `labctl mcp --http PORT --check` runs the HTTP startup checks (the same
  code the server runs) without serving: whether clients need API keys
  (`auth: required` / `none`), the config file loaded, and startup
  warnings; exit 1 if the server would refuse to start or a config file it
  would read is unparseable, unreadable, or (when named by
  `LABCTL_CONFIG`) missing. A `-c FILE` that is missing or unreadable is
  rejected by the CLI itself (exit status 2).
- `scripts/update.sh`, after restarting, shows `labctl-mcp`'s journal from
  this restart (auth mode, startup warnings) and, whenever auth is
  enabled, reminds that HTTP clients must send their API key; for any
  service that failed to start it prints that service's log since the
  restart. Before installing anything it refuses a config that doesn't
  load (YAML error or an invalid value). The MCP server prints its auth
  mode on every HTTP start and
  logs startup warnings (short keys, unknown confirm exemptions, unchecked
  Host headers; over stdio also config files it couldn't load) whatever
  `log_level` says; over HTTP an unloadable config makes it refuse to
  start instead (see Security).
- Destructive CLI commands (19: `power off`/`cycle`, `sdwire flash`/`update`/
  `host`/`unassign`, `serial send`, `actuator set`, binding verbs, recovery,
  `force-release`, `boot-test`, record removals) take `--yes/-y` and ask for
  confirmation, but only when stdin is a terminal: cron, CI, systemd, pipes
  and agents' tool calls are not asked. Scripts run from an interactive
  shell inherit the terminal and will be asked: add `--yes` to them. `power cycle`, `sdwire flash` and `sdwire update` take
  `--dry-run` (validate and print the plan; change nothing).
- `docs/OPERATIONS.md`: every CLI command, MCP tool and MCP resource
  classified as read / db-write / shared-resource / system-write /
  hardware / destructive (issue #7). A test keeps it in sync with the code.
- MCP tool annotations (`title`, `readOnlyHint`, `destructiveHint`,
  `idempotentHint`, `openWorldHint`) on all 52 tools, defined in one table in
  `mcp_server.py`. A unit test fails if a tool is added without an entry.
- `labctl mcp --host ADDR` (default `127.0.0.1`) for the HTTP transport.
- `labctl mcp` without the `mcp` extra now prints an install hint instead of
  a traceback.
- GitHub Actions CI (`.github/workflows/ci.yml`) on push and pull request:
  Python 3.10–3.13 matrix running flake8, black, isort and pytest with
  coverage (XML uploaded as an artifact), plus a gitleaks scan of the full
  git history. Reviewed gitleaks false positives are listed in
  `.gitleaksignore`.
- `labctl serial send` send pacing to avoid receiver UART RX-FIFO overrun
  on sustained sends (issue #8). A gapless burst can leave a receiver no
  window to drain its RX FIFO, dropping a contiguous mid-payload byte run.
  Two new mutually-exclusive knobs feed the payload to ser2net in delayed
  slices within a single TCP connection:
  - `--interbyte-delay-ms N` — one byte at a time, N ms between bytes.
  - `--chunk-size B --chunk-delay-ms N` — B bytes per slice, N ms between.
  Pacing applies to both send-only and `--capture` paths. Hardware/software
  flow control (RTS/CTS, XON/XOFF) is tracked separately in issue #9.

### Fixed
- `labctl mcp --http PORT` ignored PORT and always bound `127.0.0.1:8000`.
  It now binds `127.0.0.1:PORT` (or `--host`). **Deployment note:** the
  shipped systemd unit uses `--http 8080`, so a deployed server moves from
  `:8000` to `:8080`. With a loopback bind, the SDK's DNS-rebinding guard
  rejects non-localhost `Host` headers (HTTP 421).
- `labctl.sdwire` failed to import on Python 3.10 (`datetime.UTC` is
  3.11+), despite `requires-python >= 3.10`.
- Hotfix: per-connection SQLite pragmas (`busy_timeout`, `synchronous=NORMAL`,
  `foreign_keys=ON`) are now best-effort. After the WAL switch, callers
  without OS-level write permission on the DB file (e.g. users outside
  the `labctl` group running `labctl serial send`) hit
  `sqlite3.OperationalError: attempt to write a readonly database`
  at connection open, because SQLite auto-downgrades the connection to
  read-only and then rejects write-side pragmas. We now wrap each
  pragma in `try/except sqlite3.OperationalError` and log at debug.
  Writable connections still get full tuning; read-only callers keep
  working. Regression test added in `tests/unit/test_database.py`.
- Transient `sqlite3.OperationalError: database is locked` errors under
  multi-process load (monitor daemon + CLI + MCP + batch jobs hitting
  the same SQLite file). Root cause was the combination of default
  rollback-journal mode (readers and writers exclude each other across
  the whole DB), the default 5s `sqlite3.connect()` busy timeout, and
  `Database.initialize()` re-running its `sqlite_master` probe on every
  `get_database()` call. Fix:
  - `PRAGMA journal_mode=WAL` applied on first `initialize()` (persists
    in the DB file header — concurrent processes inherit it). Readers
    no longer block writers and vice versa; only writer-vs-writer is
    serialized, and labctl writes commit sub-millisecond.
  - `PRAGMA synchronous=NORMAL` (WAL-safe pairing, faster commits, a
    few-second worst-case write loss on power failure — fine for a lab
    DB).
  - Per-connection `busy_timeout` mirrors `Config.database.timeout_seconds`
    (new; default **10s**), and the same value is passed as
    `sqlite3.connect(timeout=…)`. Backstops the narrow windows WAL
    still serializes (schema migrations, WAL checkpoints).
  - `initialize()` is now cached per-process: subsequent calls on the
    same `Database` instance return immediately without re-opening a
    connection. Long-lived processes (daemon, MCP, web) pay the
    sqlite_master probe exactly once; short-lived CLI invocations still
    pay one initialize() per run.
  - New `database` config section (`database.timeout_seconds`, default
    10.0) exposed via `Config.database`. Wired through `get_database` /
    `get_manager` and the four call sites (CLI, web app, MCP server).
  - Note: WAL mode creates `-wal` and `-shm` sidecar files next to the
    DB file. Backup scripts that previously copied just `labctl.db` now
    need to include those sidecars (or quiesce the daemon and run
    `PRAGMA wal_checkpoint(TRUNCATE)` before the backup).
  - `LABCTL_DATABASE_TIMEOUT` env var overrides
    `database.timeout_seconds` at load time, parallel to the other
    `LABCTL_*` overrides. Useful for ad-hoc tuning under contention
    without editing config.yaml.
  - `INSERT OR IGNORE` on the `schema_version` bootstrap inserts
    eliminates a latent cross-process race where two fresh-DB
    initializers could both pass the `sqlite_master` probe and the
    losing one would fail with a PRIMARY KEY conflict. Independent
    of the lock fix but the WAL change made it slightly more likely
    by shrinking the serialization window.
  - `Database._init_lock` is a `threading.RLock` (not `Lock`) so a
    callback into `initialize()` while the lock is held does not
    self-deadlock. Defensive — nothing in the current codebase
    triggers re-entry.

### Added (actuators feature, P1–P7, PR #4)

First-class support for USB-controlled relays as provisioned lab
resources, with per-target purpose **bindings** (recovery_mode,
boot_select, power_button, …) so verbs are semantic
(`labctl enter-recovery jetson-nano-2`) rather than device-specific.
Built per `docs/SPEC_actuators.md`. Since #37, `pre_power` straps are
set on every power-on path (see Fixed above).

- **Schema v8** — `actuators`, `actuator_channels`, `bindings` tables
  with CHECK constraints on enum columns, UNIQUE on
  `actuator_channel_id` (one binding per channel), UNIQUE on
  `(sbc_id, purpose)` (one purpose per SBC). Migration v7→v8.
- **Driver layer** (`labctl.actuators`):
  - `RelayDriver` ABC with structured `WriteOutcome` /
    `ProbeResult` so composites can abort safely on USB drop mid-sequence.
  - `lcus1_serial` — CH340-based 4-byte ASCII protocol at 9600/8N1,
    write-only, software-tracked state, side-effect-free probe.
  - `MockRelayDriver` for tests with programmable failure modes.
  - `get_driver()` registry; future drivers raise NotImplementedError.
- **Runtime layer** (`labctl.actuators.runtime`):
  - Per-channel non-blocking locks ⇒ ChannelBusyError for concurrent
    verbs; verb/shape congruence enforced (BindingShapeError).
  - `actuate_binding` / `release_binding` / `press_binding` —
    desired_state persisted only on WriteOutcome.OK.
  - `apply_pre_power_bindings` — re-applies pre_power straps before
    `power_on` / `power_cycle` so recovery_mode survives power cycles.
  - `enter_recovery` / `exit_recovery` — pre-flight probe + power_off
    + sleep + (de)assert + power_on, with explicit abort if the
    actuator is unreachable BEFORE any power transition.
  - `apply_safe_drive_on_startup` — daemon-start reconciliation that
    leaves `desired_state=asserted` channels alone (recovery
    mid-flash survives a daemon restart) and drives everything else
    to `default_state`.
- **CLI**:
  - `labctl actuator add/list/probe/remove/set`
  - `labctl bind`, `labctl unbind`, `labctl bindings list`
  - `labctl bindings actuate / release / press / status`
  - `labctl enter-recovery / exit-recovery`
  - `power on` / `power cycle` now consult pre_power bindings.
- **MCP**: complete tool set — provisioning, binding management,
  operation verbs (claim-gated), and recovery composites.
- **SBC claim composition**: `claim_sbc` snapshot-checks per-channel
  locks; refuses with ChannelBusyError if a verb is mid-flight.
- **Wiring-polarity validation** at bind time: refuses
  `default_state == active`.
- **`pyproject.toml`**: new optional `actuators` extra pulling
  `pyserial>=3.5`.

Tests: **897/897 pass.** ~140 new tests across schema migration,
manager CRUD, driver ABC contract, LCUS-1 frame builder + I/O,
runtime verbs, composite power integration, daemon-start safe-drive,
claim composition, CLI surface, and MCP tools.

#### Post-review hardening (PR #4)

- Hardware writes from automatic power-flow paths now leave audit
  trails alongside operator-initiated verbs: `apply_pre_power_bindings`
  emits `pre_power_apply` events (one per strap driven); daemon-start
  `apply_safe_drive_on_startup` emits one synthetic `safe_drive`
  summary event with held/drove/failed counts and details.
- `_validate_actuator_device_path` now rejects path traversal:
  refuses any input containing `..` outright, then normalizes
  remaining paths with `os.path.normpath` before the allow-list
  check. Previously `/dev/lab/../etc/passwd` slipped through.
- `_audit_actuator_event` / `_audit_raw_actuator_set` / new
  `_audit_safe_drive` wrap their emit call in try/except so a
  bookkeeping failure can't fail a verb that physically succeeded.
- `_admin_actuator_ops_allowed` now logs at debug on config-load
  errors so silent gate-disables are diagnosable.
- `pre_power_apply` audit details now include `cycle_changed` so a
  paired `actuate` → `pre_power_apply` row pair (the normal
  `enter_recovery` shape) reads as "operator drove the strap, then
  the power-flow rechecked it" rather than as a double-toggle.

### Fixed
- Kasa multi-outlet strips no longer hit themselves with parallel KLAP
  handshakes during monitor cycles. Previously each outlet of an N-outlet
  strip opened its own KLAP session in parallel, so the strip
  rate-limited bursts of N concurrent auth attempts as
  `AuthenticationError`. Symptom in production logs: every monitor cycle
  produced a wave of "challenge mismatch" errors against `192.168.4.140`
  (a 6-outlet HS300) followed by an exhausted-retry ERROR per outlet,
  then a fresh wave 60 s later. Retries never helped because the cause
  was contention, not transience. Fix: a process-wide per-host state
  cache (5 s TTL) with a per-host serialization lock. The first caller
  in a cycle pays one KLAP handshake and populates is-on for every
  outlet; concurrent callers on sibling outlets read from the cache.
  Writes invalidate so the next read reflects the change.

### Added
- `labctl status` now appends the last 5 audit-log events under the SBC
  table for at-a-glance recent-action context (oldest first so the newest
  sits closest to the prompt).
- Per-SBC `power_cycle_delay_seconds` (schema v7). Acts as both the
  default when `labctl power cycle --delay` is omitted *and* the floor
  when a smaller value is passed (the CLI raises it with a warning).
  Set/clear with `labctl edit <name> --cycle-delay <seconds>`
  (negative value clears the override). Global fallback default is 3 s.

### Changed
- Kasa retry path now logs at WARNING for each retry attempt (was DEBUG,
  invisible at default log levels), logs at INFO when a retry succeeds,
  and logs at ERROR on final failure. Default retry count bumped from 1
  to 2 (3 total attempts) to absorb intermittent KLAP auth flakes.
- `labctl power cycle --delay` is now optional. Default and floor are
  resolved per-SBC: SBC value if set, otherwise 3 s. Help text corrected
  (was "default: 2s", code default was 2.0 — now 3.0).
- Monitor daemon now runs two cadences (2026-04-30):
  - **Fast track (`health.check_interval`, default 10 s)** — ping +
    serial probes, parallelized across SBCs via a thread pool. Sets
    `sbcs.status` more responsively.
  - **Slow track (`health.power_check_interval`, default 60 s)** —
    power probes, also parallelized. Stays at 60 s by default to limit
    pressure on plug controllers (Kasa KLAP especially).
  - **`health.min_sleep_seconds` (default 1.0)** — floor on the
    between-cycle sleep so a runaway cycle (elapsed ≥ interval) can't
    pin a CPU spinning.
  - **Default `check_interval` 60 s → 10 s** for fresh installs;
    existing configs keep their explicit value. Set
    `power_check_interval: 10` in config to also tighten power
    polling once Phase 2 lands (Kasa broadcast discovery).
- `HealthChecker.check_all` is now parallel (ThreadPoolExecutor,
  max 16 workers). Wall time is the *max* of per-SBC probe latencies
  rather than the sum. Per-SBC failures isolate; one bad probe
  returns an empty summary instead of dropping the row.
- `labctl status --fast` staleness threshold derives from
  `2 × power_check_interval` (was hardcoded 120 s) so it adapts when
  you change the cadence.

### Added
- `labctl status --fast` (alias `-f`) renders from the daemon's cached
  power observation instead of probing every plug live. Boot times go
  from "stuck on the slowest plug" to instant: 6.6s → 0.15s on a 6-SBC
  lab. Stale observations (older than 2× the monitor interval, default
  120s) render dimmed so it's obvious when the daemon is behind. The
  default mode still does live probing — `--fast` is opt-in. Schema v6
  adds `last_power_state` and `last_power_at` columns to `sbcs`; the
  monitor daemon UPDATEs them every cycle. 11 new tests cover the
  schema migration, manager observation API, and `--fast` rendering
  including staleness dimming and the no-observation-yet case
  (2026-04-27)

### Fixed
- `labctl connect` now puts the local TTY in raw mode for the duration
  of the session, so each keystroke is forwarded immediately. Previously
  it shelled out to `nc`/`telnet`, which left the local terminal in
  cooked/line-buffered mode — boot menus with ~3s timeouts (Jetson
  U-Boot, Raspberry Pi, etc.) silently dropped keystrokes because they
  sat in the kernel until the user hit Enter. Native loop with select()
  + tty.setraw + TCP_NODELAY; non-TTY stdin/stdout still falls back to
  `nc`. New escape sequence: Ctrl+] then 'q' (or Ctrl+\) to disconnect,
  Ctrl+] then Ctrl+] to send a literal Ctrl+]. 12 regression tests
  cover the escape state machine and TTY/non-TTY dispatch (2026-04-26)

- `labctl serial list` showed registered adapters as "unassigned" when
  their assignment rows had `serial_device_id = NULL`. Root cause:
  `ResourceManager.assign_serial_port()` only populated the FK when
  the caller explicitly supplied `serial_device_id`. Callers that
  passed only a `/dev/lab/<name>` path (MCP `assign_serial_port`,
  REST API, and CLI without `--serial-device`) left the FK NULL, so
  the two-tier adapter→port link was broken while the port itself
  kept working at the device layer.
  Fix: `assign_serial_port()` now auto-resolves the FK from
  `device_path` (expects `/dev/lab/<name>` or a bare name). New
  `labctl serial repair [--apply]` command backfills the FK for
  existing orphan rows (dry-run by default). 6 new regression tests
  cover the auto-resolve and repair paths (2026-04-19)

### Added
- Activity stream Phase D — polish (2026-04-20)
  - MCP resources `lab://activity/recent` and
    `lab://activity/{sbc_name}` now expose the most recent activity
    events as JSON
  - `labctl activity export --format ndjson` exports activity events
    for downstream processing
  - The existing claim-sweep worker now also prunes activity events
    older than 30 days
  - Regression coverage added for MCP resources, CLI export, and
    activity retention pruning
- Activity stream Phase C — source fidelity (2026-04-20)
  - MCP mutating tools now run inside `activity_context()` so audit
    events record `source=mcp` and the active MCP session ID as `actor`
    instead of falling back to `internal`
  - Flask request lifecycle now sets per-request audit attribution for
    authenticated REST API and web dashboard mutations (`api:<user>` /
    `web:<user>`)
  - Web claim endpoints now derive the claimant name from the correct
    session key (`session["user"]`)
  - Regression tests added for MCP, API-key, and logged-in web
    mutation attribution
- Activity stream Phase B — live (2026-04-19)
  - `ActivityBroadcaster` background thread polls `audit_log` every
    500ms and fans new rows to per-subscriber queues. Cross-process:
    events from CLI/MCP/daemon reach browsers because everyone writes
    to the same DB.
  - `GET /activity` — web page with live feed, source/result filter
    chips, pause/resume, and server-rendered hydration of the last
    200 events.
  - `GET /activity/stream` — Server-Sent Events endpoint, session-
    authed. 15s keepalive heartbeats.
  - `GET /api/activity` — JSON query endpoint (API-key auth), same
    filters as the CLI.
  - `labctl activity tail --follow` — streams live events by polling
    the DB directly (works when the web service is stopped).
  - Activity link added to the nav bar.
  - 9 broadcaster tests (no-replay semantics, fan-out, unsubscribe,
    SSE frame format, slow-consumer drain, hydration + live).
- `labctl services status` — reports on systemd units labctl depends
  on: `labctl-monitor`, `labctl-mcp`, `labctl-web`, and `ser2net`.
  Shows ActiveState/SubState, uptime, restart counter, and recent
  error-level journal lines for any unit that is unhealthy or has
  restarted. Exits non-zero if anything is not running. Extend the
  list with `--unit`. Non-privileged (uses `systemctl show` and
  `journalctl -u`) (2026-04-19)
- Activity stream Phase A — foundation (2026-04-19)
  - `labctl.core.audit` module: `emit()`, `activity_context()`,
    `set_context()`, redaction, millisecond timestamps
  - Schema v5: extends `audit_log` with `actor`, `source`, `result`,
    `claim_id` columns + indexes
  - CLI boundary sets actor/source context in `main()`
  - `labctl activity tail` queries the stream with
    `--sbc/--actor/--source/--result/--since/-n` filters
  - Power CLI commands emit activity events on success/failure
  - Existing manager `_audit_log` calls route through `audit.emit()`
  - 18 tests: schema migration, emit, contextvars, redaction, truncation
  - Spec: `docs/RESOLVED_SPEC_activity_stream.md`


- Hardware claims polish, Phase E (2026-04-16)
  - `ClaimsConfig.validate()` clamps invalid bounds at load time
  - `prune_released_claims()` auto-deletes old released claims (wired
    into CLI expire + MCP sweep)
  - `get_claim_metrics()` aggregate stats — exposed via `labctl claims stats`
    and `lab://claims/metrics` MCP resource
  - `AGENT_RULES.md` section 11: claim workflow, naming, duration guide
- Hardware claims operator tooling, Phase D (2026-04-16)
  - Web REST API: full claim lifecycle at `/api/claims/*`
  - Dashboard: claim badges on SBC cards (agent, time remaining, request warning)
  - SBC detail page: claim section with holder info, pending requests,
    and force-release button
  - MCP tool responses: `_claim_advisory()` appends pending release request
    notices to all 10 gated tools on success
- Hardware claims expiry and dead-session handling, Phase C (2026-04-16)
  - MCP `atexit` handler: releases this session's claims on clean exit
  - `release_dead_sessions()`: checks `kill -0 <pid>` for mcp-stdio claims;
    dead process + expired grace → auto-release as `session-lost`
  - Background daemon thread in MCP server sweeps every 30s
  - `labctl claims expire` CLI command for cron-driven sweeps
  - Grace period respected: dead sessions within grace window are left alone
- Hardware claims MCP integration, Phase B (2026-04-16)
  - MCP tools: `claim_sbc`, `release_sbc`, `renew_sbc_claim`, `list_claims`,
    `get_claim`, `request_sbc_release`, `force_release_sbc`
  - MCP resources: `lab://claims`, `lab://claims/{sbc_name}`,
    `lab://claims/history/{sbc_name}`
  - Claim enforcement on 10 mutating MCP tools — other-agent claims
    return structured `sbc_claimed` JSON errors with hints
  - Session identity via `mcp-stdio:<pid>-<start_epoch>` for stdio transport
  - Heartbeat fires on every claimant tool call (reads and writes)
- Hardware claims (exclusive access coordination), Phase A (2026-04-16)
  - SQLite schema v4 adds `claims` and `claim_requests` tables
  - Partial unique index enforces at most one active claim per SBC
  - CLI: `labctl claim`, `release`, `renew`, `force-release`, `request-release`
  - CLI: `labctl claims list | show <sbc> | history <sbc>`
  - `labctl status` surfaces the current claim holder and pending release requests
  - `labctl remove <sbc>` refuses while a claim is active (use `--force` to override)
  - Manager ops: `claim_sbc`, `release_claim`, `renew_claim`, `heartbeat_claim`,
    `get_active_claim`, `list_active_claims`, `list_claim_history`,
    `force_release_claim`, `expire_stale_claims`, `record_release_request`
  - Structured exceptions: `ClaimConflict`, `ClaimNotFoundError`, `NotClaimantError`,
    `UnknownSBCError`
  - Acquisition runs expire-stale sweep inside the transaction so past-deadline
    claims don't block new acquisitions even when no sweeper has run
  - Spec: `docs/RESOLVED_SPEC_claims.md`
- SDWire power safety interlock (2026-04-09)
  - `sdwire_to_host` rejects if SBC is powered on (prevents SD card bus contention)
  - `--force` flag (CLI) / `force` parameter (MCP) to override when SBC is halted but power on
  - `sdwire_update` and `flash_image` auto power-off SBC before switching to host
  - Best-effort: allows operation when power state is unknown
- `flash_image` MCP tool and enhanced `labctl sdwire flash` CLI (2026-04-06)
  - Supports .img, .img.xz, .img.gz compressed formats
  - Safety checks: block device size validation (max 256 GB), mount check, image format validation
  - Post-flash file copies to boot partition (e.g., custom config.txt)
  - On flash failure, SD card left on host for inspection
  - Automatic power-off before flash, optional reboot after
- MCP CRUD tools for full device lifecycle management (2026-04-04)
  - Remove tools: `remove_serial_port`, `remove_network_address`, `remove_power_plug`
  - Serial device tools: `add_serial_device`, `remove_serial_device`, `serial_discover`
  - SDWire tools: `sdwire_add`, `sdwire_remove`, `sdwire_assign`, `sdwire_unassign`, `sdwire_discover`
  - AI assistants can now fully manage lab resources without CLI
- `/deploy-and-test` Claude Code skill (2026-04-02)
  - Orchestrates build, deploy, boot, capture, and analysis via MCP tools
  - Auto-discovers config from `.claude/deploy-config.json`, `CLAUDE.md`, or user prompts
  - Boot reliability testing mode with `--runs N`
  - Located at `skills/deploy-and-test.md`, opt in via project settings.json
- Serial I/O and boot test tools (2026-04-02)
  - `labctl serial capture <port> --timeout N --until <pattern>` — capture serial output with timeout or pattern match
  - `labctl serial send <port> <data>` — send data to serial port, optional `--capture` for response
  - `labctl boot-test <sbc>` — automated boot reliability testing: deploy, reboot N times, report success rate
  - MCP tools: `serial_capture`, `serial_send`, `boot_test`
  - Port name resolution: accepts port alias or SBC name (defaults to console port)
  - 33 new tests for serial capture, send, and boot test
- SDWire SD card multiplexer support (2026-03-31)
  - Supports SDWire, SDWireC, and SDWire3 devices via `sdwire` Python library
  - `labctl sdwire` CLI command group: discover, add, remove, list, assign, unassign, dut, host, flash, update
  - `labctl sdwire flash <sbc> <image>` — automated workflow: switch to host, dd image, switch to DUT, power cycle
  - `labctl sdwire update <sbc> -p N -c src:dest -r old:new -d file` — atomic partition operations: copy, rename, delete files, optional reboot
  - Destination paths relative to partition root (e.g., `kernel.img` not `/boot/firmware/kernel.img`)
  - Database schema v3: `sdwire_devices` and `sdwire_assignments` tables
  - SDWire shown in `labctl info` output
  - MCP resource `lab://sdwire-devices` and tools `sdwire_to_dut`, `sdwire_to_host`, `sdwire_update`
  - Export/import includes SDWire device assignments
  - Sudoers-based privilege escalation for SD card mount/umount/dd/sync operations (enables MCP server to manage SD cards without running as root)
  - 55 new tests (322 total)
- Global `--delay` / `-d` CLI option (2026-03-29)
  - Adds a delay in seconds before any command executes
  - Useful for chaining commands after power cycles (e.g., `labctl -d 30 health-check`)
  - Suppressed with `--quiet`, prints "Waiting Xs..." otherwise
- MCP (Model Context Protocol) server for AI integration (2026-03-28)
  - `labctl mcp` command — stdio (default) and HTTP transports
  - 7 resources: lab://sbcs, lab://sbcs/{name}, lab://power/{name},
    lab://serial-devices, lab://ports, lab://health/{name}, lab://status
  - 10 tools: power_on/off/cycle, run_health_check, add/remove/update_sbc,
    assign_serial_port, assign_power_plug, set_network_address
  - 2 prompts: debug-sbc (guided debugging), lab-report (status overview)
  - Uses official `mcp` Python SDK with FastMCP
  - 28 comprehensive tests for tools and resources
- Two-tier serial device management (2026-03-28)
  - `serial_devices` database table for registering physical USB-serial adapters
  - `labctl serial` CLI command group: discover, add, remove, list, rename, udev
  - Port assignments now support `--alias` for human-friendly names and `--serial-device` to link to registered adapters
  - `labctl connect` resolves by alias, SBC name, or device path
  - `labctl serial udev --install --reload` generates udev rules from database (replaces manual YAML editing)
  - Pure-Python USB discovery via `/sys` and `udevadm` (no external script dependency)
  - Database schema v2 migration (adds serial_devices table, alias/serial_device_id columns to serial_ports)
  - Export/import includes serial devices and port aliases
  - Web UI updated: alias field in port assignment form, alias column in port table
  - REST API updated: serial device endpoints, alias in port endpoints
  - Udev rules file group-writable by labctl group (no sudo needed for install)
  - Sudoers entries for passwordless udevadm and ser2net restart
- Kasa power retry logic (2026-03-28)
  - Retries up to 2 times on transient KLAP authentication failures
  - Handles intermittent HS300 firmware handshake errors transparently
- Native HTTPS support for web server (2026-03-28)
  - `--cert` and `--key` CLI flags on `labctl web` command
  - `web:` config section for persistent SSL configuration (cert_file, key_file)
  - Documentation for self-signed certificate generation and setup
  - Systemd service updated with SSL cert read access and port 443 capability
- Kasa Smart Power Strip support (2026-03-28)
  - Auto-detects plugs vs strips via `kasa.Discover.discover_single()`
  - Multi-outlet control using `plug_index` (1-based) for individual outlets
  - TP-Link cloud credential support via `kasa:` config section (required for KLAP devices)
  - Proper async cleanup (`device.disconnect()`) to prevent unclosed session warnings
  - Detailed logging at all levels (DEBUG/INFO/ERROR) for troubleshooting
- SBC renaming support (2026-03-28)
  - `labctl edit <name> --rename <new-name>` CLI command
  - Rename via REST API (`PUT /api/sbcs/<name>` with `{"name": "new-name"}`)
  - Rename via web UI edit form
- CLI logging initialization (2026-03-28)
  - `logging.basicConfig()` wired to config `log_level` in CLI entrypoint
  - `-v` flag sets DEBUG, `-q` flag sets WARNING
  - Log output goes to stderr to avoid interfering with command output
- `scripts/kasa-debug.py` — standalone debug script for Kasa device troubleshooting
  - Device discovery, status, and power control
  - `test-auth` action with credential hash diagnostics
  - Verbose mode includes python-kasa internal debug output

### Changed
- Default log level changed from INFO to WARNING (2026-03-28)
- Kasa controller logging lowered from INFO/ERROR to DEBUG (2026-03-28)
  - Prevents log noise in `labctl status` output
- `labctl ser2net generate` uses port alias as connection name when available (2026-03-28)
- `labctl ser2net reload` auto-escalates to sudo when needed (2026-03-28)

### Fixed
- Critical: `get_status_history()` and `get_uptime()` called nonexistent `execute_query()` (2026-04-03)
  - Replaced with `execute()`, fixed tuple indexing to dict-style access for `sqlite3.Row`
- Critical: Open redirect in login — `next` parameter now rejects absolute and protocol-relative URLs (2026-04-03)
- Path traversal protection in SDWire file operations (2026-04-03)
  - Copy, rename, and delete paths validated via `realpath` to stay under mount point
- Null checks after `execute_one()` on 5 insert-then-retrieve sites in manager (2026-04-03)
- Power controller error handling improvements (2026-04-03)
  - Added warning-level logging to Tasmota/Shelly bare exception handlers
  - Added timeout to Kasa `future.result()` to prevent indefinite blocking
  - Fixed missing space in Kasa error message formatting
- SerialProxy thread safety fixes (2026-04-03)
  - `asyncio.Lock` for write lock acquisition to prevent TOCTOU race
  - Snapshot `clients` dict before broadcast iteration
  - Guard orphaned `create_task(self.stop())` with state check
- ser2net generate: add /dev/lab/ prefix for bare device names (2026-04-09)
- ser2net format string: revert to `<baud><parity><databits><stopbits>` (e.g. `115200n81`) — ser2net rejects the comma-separated form with "unknown parameter 8n1" (2026-04-16)
- Monitor daemon: `AlertManager.trigger()` call on power state change used kwargs instead of a single `Alert` object, raising `TypeError` each cycle. The uncaught exception aborted `run_once()` mid-iteration, preventing DB status updates for any SBCs processed after the crashing one. Added regression tests for `MonitorDaemon` (2026-04-17)
- Consolidated SBC.to_dict() serialization, eliminating duplication between MCP and API (2026-04-03)
- Atomic upsert (INSERT...ON CONFLICT) for serial ports, network addresses, power plugs, SDWire assignments (2026-04-03)
- Config load exception now logs warning instead of silently continuing (2026-04-03)
- SessionLogger rotation handles disk errors without leaking file handles (2026-04-03)
- ser2net format string: extracted PARITY_CHARS constant (2026-04-03)
- Extracted `_load_serial_device()` helper, eliminating 3x code duplication in manager (2026-04-03)
- Removed unused `_connection` field from Database class (2026-04-03)
- Simplified redundant `is True`/`is False` checks in Shelly controller (2026-04-03)
- SessionLogger timestamps now include milliseconds to prevent collision (2026-04-03)
- MCP parameter validation: `power_cycle` rejects negative delay, `boot_test` requires runs >= 1 and timeout > 0 (2026-04-03)
- Power control API rate limiting: 5s minimum between power cycles per SBC (HTTP 429) (2026-04-03)
- Health check power probe using wrong function signature (2026-03-28)
  - `get_controller(sbc.power_plug)` → `PowerController.from_plug(sbc.power_plug)`
- Monitor daemon ping failing under systemd sandbox (2026-03-28)
  - Removed `NoNewPrivileges=yes`, added `AmbientCapabilities=CAP_NET_RAW`
- Kasa unclosed aiohttp sessions on authentication failure (2026-03-28)
  - `_get_device()` now disconnects device in all error paths
- USB serial discovery returning root hub path instead of device-specific paths (2026-03-28)
- Authentication system (2026-03-06)
  - Session-based web login with username/password
  - API key authentication via `X-API-Key` header for REST endpoints
  - CSRF protection on all web POST/PUT/DELETE forms
  - Auth disabled by default — existing deployments unaffected
  - `/api/health` remains open without authentication for monitoring tools
  - `AuthConfig` and `UserConfig` dataclasses in config module
  - Login page template with dark theme styling
  - Logout button in navigation bar when logged in
  - `labctl user` CLI command group:
    - `labctl user hash-password` — generate werkzeug password hash
    - `labctl user generate-key` — generate random API key
    - `labctl user add <username>` — interactive user creation with YAML output
    - `labctl user verify <username>` — verify password against config
  - Auth section in `config/labctl.yaml.example`
  - 14 authentication integration tests (188 total)
  - `[tool.setuptools.package-data]` in pyproject.toml for templates and static files
- Project documentation structure
  - ARCHITECTURE.md - System design and component specifications
  - IMPLEMENTATION.md - Milestone-based TODO lists
  - AGENT_RULES.md - Development process and standards
  - STATUS.md - Current project state tracking
  - CHANGELOG.md - This file
- M1.1 Project Setup (2025-12-31)
  - Created project directory structure (src/labctl, tests, scripts, config, docs)
  - Added pyproject.toml with dependencies (click, pyyaml, requests)
  - Created virtual environment with dev tools (pytest, black, isort, flake8)
  - Installed ser2net system package
- M1.2 udev Rules System (2025-12-31)
  - Created `scripts/discover-usb-serial.sh` for USB device enumeration
  - Created `scripts/generate-udev-rules.py` for rule generation from YAML mapping
  - Created `scripts/install-udev.sh` for udev rules installation
  - Created `docs/HARDWARE_MAP.md` with USB topology documentation
  - Symlinks now created under `/dev/lab/` for deterministic device access
- M1.3 ser2net Configuration (2025-12-31)
  - Created `src/labctl/serial/ser2net.py` for config generation
  - Support for baud rate, parity, local-only connections
  - Generated config for 5 ports on TCP 4000-4004
  - All ports verified accessible via TCP
- M1.4 Basic CLI Structure (2025-12-31)
  - Created `src/labctl/cli.py` with Click framework
  - Implemented `labctl ports` - lists configured serial ports with TCP mappings
  - Implemented `labctl connect <port>` - connects via TCP or direct serial
  - Added 8 CLI integration tests
- M1.5 Configuration File (2025-12-31)
  - Created `src/labctl/core/config.py` with Config dataclasses
  - YAML config loading from ~/.config/labctl/config.yaml
  - Environment variable overrides (LABCTL_DEV_DIR, LABCTL_BASE_TCP_PORT, etc.)
  - Added `-c/--config` CLI option
  - Added 17 unit tests for config module
  - **Milestone 1 Complete!**
- M2.1-2.5 Data Layer (2025-12-31)
  - Created `src/labctl/core/database.py` with SQLite schema
    - Tables: sbcs, serial_ports, network_addresses, power_plugs, status_log, audit_log
    - Foreign keys with cascade delete
    - Schema versioning support
  - Created `src/labctl/core/models.py` with data models
    - SBC, SerialPort, NetworkAddress, PowerPlug dataclasses
    - Status, PortType, AddressType, PlugType enums
    - from_row() methods for database deserialization
  - Created `src/labctl/core/manager.py` with ResourceManager
    - Full CRUD operations for SBCs
    - Serial port, network address, power plug assignment
    - Audit logging for all operations
  - Added CLI SBC management commands
    - `labctl list` - tabular output with filters (--project, --status)
    - `labctl add <name>` - create SBC with options
    - `labctl remove <name>` - delete with confirmation
    - `labctl info <name>` - detailed SBC view
    - `labctl edit <name>` - update properties
  - Added CLI port assignment commands
    - `labctl port assign <sbc> <type> <device>` - with auto TCP port
    - `labctl port remove <sbc> <type>`
    - `labctl port list` - all port assignments
  - Added 27 new tests (8 database, 19 manager)
  - Total: 62 tests passing
- M2.6-2.7 Network and ser2net Commands (2025-12-31)
  - Added `labctl network set <sbc> <type> <ip>` with --mac, --hostname options
  - Added `labctl network remove <sbc> <type>`
  - Added `labctl ser2net generate` - generates config from database
    - Supports --output file and --install flag
  - Added `labctl ser2net reload` - restarts ser2net service
  - **Milestone 2 Complete!**
- M3 Power Control (2025-12-31)
  - Created power module `src/labctl/power/` with controller framework
    - PowerController ABC with power_on, power_off, power_cycle, get_state
    - PowerState enum (ON, OFF, UNKNOWN)
    - Factory function get_controller() for plug type dispatch
  - Implemented TasmotaController for Tasmota smart plugs
    - HTTP API client with multi-relay support
  - Implemented ShellyController for Shelly devices
  - Implemented KasaController stub for TP-Link Kasa (requires python-kasa)
  - Added CLI plug commands
    - `labctl plug assign <sbc> <type> <address>` with --index option
    - `labctl plug remove <sbc>`
  - Added CLI power commands
    - `labctl power on/off/cycle/status <sbc>`
    - `labctl power-all on|off` with --project filter
  - Added 19 power module tests (81 total)
  - **Milestone 3 Complete!**
- M4 CLI Completion (2025-12-31)
  - Added `labctl console <sbc>` - connect to SBC's serial console by name
    - Looks up port from database, supports --type for jtag/debug
  - Added `labctl ssh <sbc>` - SSH to SBC by name
    - Looks up IP from database, uses configured ssh_user
    - Supports --user override
  - Added `labctl status` - overview with color-coded status and power state
  - Added `labctl export` - export SBCs to YAML/JSON
  - Added `labctl import <file>` - import SBCs with --update option
  - Added `labctl completion` - shell completion for bash/zsh/fish
  - **Milestone 4 Complete!**
- M5 Web Interface (2025-12-31)
  - Created Flask web module with application factory pattern
  - Implemented REST API endpoints:
    - `GET/POST /api/sbcs` - list and create SBCs
    - `GET/PUT/DELETE /api/sbcs/<name>` - CRUD operations
    - `GET/POST /api/sbcs/<name>/power` - power status and control
    - `GET /api/ports` - list serial ports
    - `GET /api/health` and `/api/status` - system status
  - Created web dashboard with dark theme:
    - Dashboard page with SBC card grid
    - SBC detail page with all information
    - Power control buttons (on/off/cycle)
    - Status indicators and responsive layout
  - Added `labctl web` command with --host, --port, --debug options
  - **Milestone 5 Complete!**
- M6 Multi-Client Serial Access (2026-01-01)
  - Created serial proxy module `src/labctl/serial/proxy.py`
    - SerialProxy class with asyncio-based fan-out architecture
    - First-writer-wins write lock policy
    - Multiple readers can view console output simultaneously
    - ProxyManager for managing multiple proxy instances
  - Added session logging
    - SessionLogger class for timestamped traffic logs
    - Logs stored in ~/.local/share/labctl/logs/
    - Format: [timestamp] [direction] data
  - Added ProxyConfig to config.py
    - Configurable port range (default 5000-5099)
    - Write policy selection (first, all, queue)
    - Max clients per proxy, idle timeout
  - Added CLI proxy commands
    - `labctl proxy start <sbc>` - start proxy for SBC (foreground)
    - `labctl proxy list` - list running proxies (placeholder)
    - `labctl sessions [sbc]` - list connected clients (placeholder)
  - Added web console with xterm.js
    - WebSocket bridge for browser-to-proxy communication
    - Console page at /sbc/<name>/console
    - Full terminal emulator in browser
  - Added 26 proxy tests (143 total)
  - **Milestone 6 Complete!**
- M7 Monitoring and Health (2026-01-01)
  - Created health check module `src/labctl/health/`
    - HealthChecker class with ping, serial, and power checks
    - CheckResult and HealthCheckSummary dataclasses
    - Automatic status determination based on check results
  - Added alerting framework
    - Alert and AlertLevel for structured notifications
    - AlertHandler ABC with pluggable handlers
    - LogAlertHandler for file-based alerts
    - ConsoleAlertHandler for terminal output
    - EmailAlertHandler and SlackAlertHandler stubs for future
    - AlertManager for dispatching to multiple handlers
  - Created monitoring daemon
    - MonitorDaemon class for periodic health checks
    - Configurable check interval
    - Automatic status updates on check results
    - Alert triggering on status/power changes
  - Added status tracking
    - log_status() method writes to status_log table
    - get_status_history() for retrieving history
    - cleanup_old_status_logs() for retention management
  - Added HealthConfig to configuration
    - check_interval, ping_timeout, serial_timeout
    - status_retention_days, alert_log_path
    - alert_on_offline, alert_on_power_change options
  - Added CLI commands
    - `labctl health-check` - run health checks on SBCs
      - --type ping|serial|power|all filter
      - --sbc to check single SBC
      - --update to update status in database
    - `labctl monitor` - start monitoring daemon
      - --interval to override check frequency
      - --no-update, --no-alerts options
  - Added web endpoints
    - GET /api/sbcs/<name>/history - status history
    - GET /api/health/check - run health checks via API
    - Status history page at /sbc/<name>/history
  - Added 28 health module tests (171 total)
  - **Milestone 7 Complete!**
- Deferred Items Implementation (2026-01-01)
  - CLI Enhancements:
    - `labctl log <sbc>` - capture serial output to timestamped file
      - `--follow/-f` for continuous output
      - `--lines/-n` to capture N lines then exit
      - `--timestamp/--no-timestamp` for timestamp prefixes
    - `labctl status --watch` - continuous status update display
    - `labctl port list --unassigned` - show unassigned /dev/lab/* devices
    - `-q/--quiet` global flag for suppressed output
    - Command aliases: ls=list, rm=remove, delete=remove, show=info
  - Web Interface:
    - SBC edit form on detail page
    - Port/network/plug assignment forms
    - Settings page with configuration display
    - Settings link in navigation
    - GET /api/sbcs/<name>/console/info endpoint
    - GET /api/sbcs/<name>/uptime endpoint
  - Infrastructure:
    - Systemd service files (labctl-monitor.service, labctl-web.service)
    - Service installation script (scripts/install-services.sh)
    - Session log rotation with size-based rotation and compression
    - Old log cleanup based on retention period
  - Health Monitoring:
    - Uptime tracking with current uptime and 24h percentage
    - Serial probe with string/response verification
    - `serial_probe()` method for active serial testing

### Changed
- Moved documentation files to docs/ folder (AGENT_RULES.md, IMPLEMENTATION.md, DECISIONS.md)
- Fixed README.md and CLAUDE.md paths to reference docs/ folder

[Unreleased]: https://github.com/johnjezl/Embedded-Lab-Control/compare/v0.3.0...HEAD
[0.3.0]: https://github.com/johnjezl/Embedded-Lab-Control/compare/v0.2.1...v0.3.0
[0.2.1]: https://github.com/johnjezl/Embedded-Lab-Control/compare/v0.2.0...v0.2.1
[0.2.0]: https://github.com/johnjezl/Embedded-Lab-Control/releases/tag/v0.2.0
