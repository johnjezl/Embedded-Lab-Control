---
name: deploy-and-test
description: Build, deploy to hardware via SDWire, boot, capture serial output, and analyze results. Use when the user says "deploy", "test on hardware", "flash and boot", "deploy and test", or invokes /deploy-and-test.
argument-hint: "[sbc-name] [--runs N]"
---

<!-- labctl-bundled-skill: deploy-and-test rev=5 sha256=8e1bf7dc8418cf14a066803d188598a7af589d225175c759c6da7c8a3cb675a4. Installed by `labctl skill install`, which may replace this file on an update. If you adapt it into your project's own skill, delete this line: labctl then never replaces or removes it. -->

# Deploy and Test Skill

Orchestrate the full embedded development inner loop: build, deploy to hardware, boot, capture serial output, and analyze results.

You call labctl MCP tools for all hardware operations. You do NOT interact with hardware directly.

To use this skill, install it with `labctl skill install deploy-and-test` in your project (or `labctl skill install deploy-and-test --user` for all your projects).

### Confirming destructive tools

`sdwire_update`, `power_cycle` and `boot_test` are destructive. By default (`mcp.confirm_destructive`) the first call does nothing: it returns `"status": "confirmation_required"` with a plan and a `confirm_token`. Check the plan, then call the same tool again with exactly the same arguments plus `confirm_token=<token>`. The token is single-use and expires after 120 seconds. In the steps below, "call X" means both calls whenever the first one asks for confirmation.

## Step 0: Resolve Configuration

Determine the deploy configuration from these sources, in priority order:

1. **Arguments**: The user may specify the target SBC name and/or `--runs N` in `$ARGUMENTS`
2. **Deploy config file**: Read `.claude/deploy-config.json` if it exists. Format:
   ```json
   {
     "targets": {
       "sbc-name": {
         "build_command": "make kernel PLATFORM=RASPI5",
         "binary": "build/kernel/slmos.bin",
         "sd_dest": "kernel_2712.img",
         "partition": 1,
         "serial_port": "pi-5-1-console",
         "success_pattern": "slmos>",
         "boot_timeout": 30
       }
     },
     "default_target": "sbc-name"
   }
   ```
3. **CLAUDE.md / project docs**: Look for build commands, output paths, deploy targets
4. **Ask the user**: For anything not found above

You need all of these to proceed:
- `build_command` — how to build (e.g., `make kernel PLATFORM=RASPI5`)
- `binary` — path to the built artifact
- `sbc_name` — target SBC name in labctl
- `sd_dest` — destination filename on the SD card
- `partition` — SD card partition number (typically 1)
- `success_pattern` — regex to match in serial output for success
- `boot_timeout` — seconds to wait for boot (default: 30)

## Step 0b: Make the binary reachable by the MCP server

The MCP server runs on the lab host and cannot read paths on your machine, and it never accepts a relative path like `build/kernel/slmos.bin`. Use one of these:

- **Upload it** (HTTP transport; needs `mcp.upload_dir` on the server). Use the same API key as the MCP connection:
  ```bash
  curl --fail-with-body -T <binary> -H "Authorization: Bearer $LABCTL_API_KEY" \
    "<mcp-url>/images/<name>?sha256=$(sha256sum <binary> | cut -d' ' -f1)"
  ```
  `<mcp-url>` is the base of the MCP server's URL (its `/mcp` endpoint without `/mcp`): `http://127.0.0.1:8080` on the lab host with the shipped service, or `https://<lab-host>:<port>` when TLS and a non-loopback `--host` are set up.
  Then pass the bare `<name>` (no `/`) as the source. `list_images` shows what is uploaded.
- **Absolute host path** (when the server runs on the same machine as the build): pass the binary's absolute path. It must be inside a directory listed in `mcp.allowed_read_paths`.

Below, `<image>` means that bare name or absolute path.

## Step 1: Build

Run the build command via Bash. If it fails, report the error with the relevant compiler output and stop.

Report: `Build: <command> ... OK (Xs)` or `Build: FAILED`

## Step 1b: Claim the board

Claim the board after the build succeeds (and the binary is uploaded), right before the first hardware step: a failed build then never holds a board, and other agents can use it while you compile.

Call `claim_sbc(sbc_name=<sbc>, hold="session", reason="deploy-and-test: <what you are testing>", custody_id=<task id>)`. `custody_id` is who you are for custody (at most 128 characters, e.g. `deploy-and-test:<project>:<branch>`): pass the same custody_id across the sessions of one task, so that a later session recognizes your own earlier claims and reports only what others did since. It grants no claim rights. When the lab sets `claims.require_claim`, the hardware tools refuse an unclaimed board; in every case the claim stops other agents from power-cycling it mid-test. If another agent holds it (`"error": "sbc_claimed"`), report who and stop; don't override. Optionally ask them with `request_sbc_release(sbc_name=<sbc>, reason=...)`.

**How long it lasts.** A session claim lasts as long as your MCP session, however long you spend between calls (building, reading output), so there is nothing to size or renew. Over HTTP each tool call you make keeps it, and it expires after `claims.session_timeout_minutes` (30 unless configured) without one. If `claim_sbc` answers `session_hold_unavailable` (an HTTP server without API keys), claim for a fixed time instead: `duration_minutes` covering the whole run, including the gaps between your calls (about 10 minutes for a single deploy and boot, plus image copy time; for `boot_test`, `runs × (boot_timeout + cycle delay + ~5 s)` plus the deploy and a few minutes' margin), and `renew_sbc_claim` before a long pause.

Tool results about a board you claimed have a second content block, a JSON object with `claim_status` and, when a claim of yours is about to expire or has lapsed, `claim_warnings`. A lapse warning means your claim ended (it expired, was force-released, or your session was lost) and nobody has claimed the board since: the board was unprotected from then on. Report it, and claim it again before going on.

If a long call stops because of a claim (`boot_test` starts with `Stopped: <reason>` and reports `Result: INCOMPLETE` or `STOPPED before the first run`; `sdwire_update`/`flash_image` say `Not power cycled: ...`/`Not powered on: ...` when your claim was lost, or `<board> is left off ... because '<board>' is now claimed by '<agent>'`), your claim was released or someone else claimed the board or one sharing its hardware: report it, and that the board may be left off, and stop. Don't claim it again to carry on.

**If that block has `server_outdated`**, labctl was updated and the MCP server you are using still runs the old code. Do what it says before more hardware work. Over stdio: finish the step you are in, release the claim, have labctl reconnected (`/mcp` in Claude Code; ask the user if you can't) or start a new session, then claim the board again. Over HTTP reconnecting doesn't help: tell the user the service needs a restart.

**Read the custody block.** The claim result's `custody` says what labctl recorded about the board since your last claim with that custody_id ended: other holders (with their release statements and the changes they declared), actions outside any claim, the last release's `last_fingerprint`, and a `warning` when the last holder left the board not functional or ended without a statement. Custody reports only recorded activity: changes over SSH to the board's OS, direct ser2net connections and work at the bench are not recorded, so "no activity" means none on record. Compare the last fingerprint with the board before relying on what you remember, and tell the user about a warning. `get_custody(sbc_name=<sbc>)` has the full record.

If `claim_sbc` answers `"error": "nonfunctional_unacknowledged"`, the board was last released as not functional and this lab requires an acknowledgement before claiming it: read the custody block in that answer, then call `claim_sbc` again with the same arguments plus `acknowledge_nonfunctional=true`.

**You may change the board as the task needs** (install packages, change boot entries, write images), provided you leave it functional. Record each change as you make it with `record_change(sbc_name=<sbc>, category=<software|boot|storage|firmware|config|hardware|other>, description=<what you changed>, revert_hint=<how to undo it>)`, for example after Step 2 `category="storage"`, `description="<sd_dest> on partition <N> replaced with <binary> (<git revision>)"`. Later holders see these under your claim. You can only record while you hold the claim, so record before releasing.

**Release on every path.** Call `release_sbc(sbc_name=<sbc>)` as soon as you are done with the board: after the report (pass or fail), and also when you stop early (deploy failure, boot timeout, a confirmation you decided not to give, or the user cancelling). Pass a release statement: `summary` (what you did), `functional_state` (what the board does at power-on now, e.g. "boots the test kernel to slmos>"), `functional` (`"yes"`, `"no"` if you know you left it broken, else `"unknown"`) and a `fingerprint` the next holder can check against the board (string keys and values, e.g. `{"<sd_dest> sha256": "<hash>"}`; `sdwire_hash` gives a file's hash). If you are interrupted before you can release it, the claim ends by itself, but not always at once. A stdio MCP server ends its session's claims when the session ends (with no release statement: the next holder is told the board's state is unknown, so release it yourself with a statement when you can); if the server was killed, they expire `claims.session_timeout_minutes` after its last heartbeat. An HTTP session claim lasts until `claims.session_timeout_minutes` after your last call (a fixed claim, until it expires), plus the grace period (`claims.grace_period_seconds`).

## Step 2: Deploy

Call the `sdwire_update` MCP tool:
```
sdwire_update(sbc_name=<sbc>, partition=<N>, copies=["<image>:<sd_dest>"])
```

This powers the board off before switching the card to the host. Without `reboot=true` the board stays off until Step 3.

If deploy fails, report the error and stop.

Report: `Deploy: <binary> -> <sd_dest> (partition <N>) ... OK`

## Step 3: Boot and Capture

Power cycle the SBC and capture serial output.

Call the `power_cycle` MCP tool:
```
power_cycle(sbc_name=<sbc>)
```

Then immediately call `serial_capture`:
```
serial_capture(port_name=<sbc_name or serial_port>, timeout=<boot_timeout>, until_pattern=<success_pattern>)
```

If the board needs a key at a boot prompt first (UEFI F11, U-Boot autoboot), use `serial_expect_send` for it instead: it sends as soon as the prompt appears.

If `serial_capture` is not available, inform the user to check the serial console manually.

Report: `Boot: Waiting for '<pattern>' ...`

## Step 4: Analyze and Report

Parse the captured serial output and report:

- **Success/failure**: Did the success pattern appear?
- **Boot time**: How long until the pattern matched (from serial_capture elapsed time)
- **Errors**: Look for lines containing `[ERROR]`, `[FAIL]`, `panic`, `fault`, `exception` (case-insensitive)
- **Warnings**: Look for lines containing `[WARN]`, `warning` (case-insensitive)
- **Summary**: Brief assessment

Format the report like this:
```
Deploy & Test: <sbc_name>
------------------------------
Build:   <command> ... OK (Xs)
Deploy:  <binary> -> <sd_dest> (partition N) ... OK
Boot:    Waiting for '<pattern>' ...

Result:  PASS (Xs to pattern match)

Warnings:
  - <any warning lines from output>

Errors:
  - <any error lines from output>
  (or "No errors detected.")
```

## Boot Reliability Testing Mode

If the user specifies `--runs N` in arguments or asks for "boot reliability" / "test N times":

Call the `boot_test` MCP tool:
```
boot_test(sbc_name=<sbc>, expect_pattern=<pattern>, runs=<N>, timeout=<boot_timeout>, image=<image>, dest=<sd_dest>, partition=<partition>)
```

The `boot_test` tool handles deploy, repeated power cycling, and serial capture internally. Report its output directly. Claim the board for the whole test first (Step 1b sizes it); `boot_test` keeps that claim alive while it runs, and stops early (its result starts with `Stopped: <reason>`) if the claim is lost or someone else claims the board. Report a stopped test as incomplete, not as a pass rate.

If a failed boot can fall back to another OS on this board (e.g. Linux on the SD card), add `stop_on_failure=true`: the next run would otherwise cut its power without a shutdown. A test it ended says `stopped_early: true` and leaves the board as the failed run left it: report it as incomplete, with the console output it quotes.

If `boot_test` is not available, loop Steps 2-4 manually N times and report aggregate results (with a fixed claim, call `renew_sbc_claim` between iterations if the loop may outlast it).

Release the claim when the test is done (Step 1b).

## Error Handling

In every case below that stops the workflow after Step 1b, call `release_sbc(sbc_name=<sbc>, ...)` with the release statement Step 1b describes (`summary`, `functional_state`, `functional`, `fingerprint`; `functional="no"` or `"unknown"` if the failure may have left the board broken) before you finish.

- **Build failure**: Show the last 30 lines of build output. Do not proceed to deploy. (The board isn't claimed yet.)
- **Deploy failure**: Report the MCP tool error and release the claim. Common causes: SDWire not assigned, block device not found, SD card not in host mode, a source path outside `mcp.allowed_read_paths`, or an image name that was never uploaded.
- **Claim refused**: Another agent holds the board (`sbc_claimed`). Report the holder and stop. Optionally call `request_sbc_release(sbc_name=<sbc>, reason=...)` to ask them to release it. If the refusal is `nonfunctional_unacknowledged`, the board was last released as not functional: read the custody block in the answer (tell the user what it says), and only then claim again with `acknowledge_nonfunctional=true`.
- **Claim lost or taken mid-run**: `boot_test` starts with `Stopped: <reason>`, or `sdwire_update`/`flash_image` say the board was left off (not power cycled or powered on) and why. Your claim was released, or someone else claimed the board or one sharing its hardware: report it (the board may be off) and stop; don't re-claim it to carry on.
- **Flash stopped**: `flash_image` says `Flash timed out after Ns, and was stopped` or `Flash stalled (no progress for Ns), and was stopped` (a failing or very slow card; the card is incomplete and left on the host). Report it and the card's likely state; don't retry on a card that stalled. If it says `could not be confirmed stopped` and `the card may still be being written; don't switch or pull it` (also possible from `sdwire_update` and `boot_test`'s deploy), the write is stuck: report that, don't call sdwire tools or power tools on that board, and, unlike the other cases here, don't release the claim (it is renewed until the write ends, so the board doesn't look free mid-write); tell the user the card may need to be pulled.
- **Confirmation required**: This is not an error. Repeat the call with the returned `confirm_token`. If you decide not to confirm, release the claim.
- **Boot timeout**: Report the last few lines of captured output (helps diagnose where boot stalled). Mark as FAIL, and release the claim once you are done.
- **No serial port**: If the SBC has no console port configured, warn the user but still deploy. Skip capture step.
- **MCP tool not available**: If an MCP tool is not connected, tell the user which labctl MCP tools are required and how to connect them.
