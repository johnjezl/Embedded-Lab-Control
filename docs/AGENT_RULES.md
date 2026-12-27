# Lab Controller System - Agent Rules of Engagement

## Purpose

This document defines the processes, standards, and checkpoints that govern autonomous agent development on this project. Following these rules ensures consistent progress, maintainable code, and appropriate human oversight.

---

## Icon Key for TODO Items

| Icon | Meaning |
|------|---------|
| ☐ | Not started |
| ✅ | Complete |
| ⏸️ | Deferred to later phase |
| 🔗 | Has dependency on another milestone (shown as ⏸️🔗 or ☐🔗) |

---

## 1. Development Workflow

### 1.1 Session Startup Protocol

At the start of each development session, the agent MUST:

1. **Review current state**
   - Read `IMPLEMENTATION.md` to identify current milestone and next TODO
   - Check `CHANGELOG.md` for recent changes
   - Review any open issues or blockers noted in `STATUS.md`

2. **Confirm context**
   - State the current milestone and sub-task to the user
   - Confirm understanding before proceeding

3. **Set up the scratch environment** (see 1.2)
   - `s="$(scripts/dev-scratch.sh)" && eval "$s" && labctl ...` (this form)
     for any labctl code outside pytest; never let it reach the
     production config, database or ports

4. **Verify environment**
   - Confirm project directory exists and is accessible
   - Verify git status (clean working tree or note uncommitted changes)
   - Check that tests pass before making changes

### 1.2 Production Safety

This machine is the production lab host as well as a development machine:
labctl's default config, `/etc/labctl/config.yaml`, points at the live
database (`/var/lib/labctl/labctl.db`), and the services listen on ports
5000 (web) and 8080 (MCP). On 2026-12-13 a sub-agent's one-off probe ran
labctl code without `-c`, upgraded the production database's schema and
took labctl down until the new code was deployed (#112, #113).
`tests/conftest.py` isolates pytest; nothing else is isolated.

**The rule.** Every agent follows it, and every sub-agent brief carries it
as written here:

> 1. Never run labctl code outside pytest (the CLI, `CliRunner`,
>    `python -c`, a dev server, a probe script) without `-c` (or the
>    environment `scripts/dev-scratch.sh` prints) pointing at a config in a
>    scratch directory with a scratch `database_path`. `-c` alone is not
>    enough: `LABCTL_*` overrides in the environment (`LABCTL_DATABASE_PATH`
>    and others) beat the config file, so none may be inherited; use the
>    script's environment, or unset them first.
> 2. Never start the web or MCP server against the production database or
>    on its ports (5000, 8080).
> 3. Don't call the labctl MCP tools while developing unless the task is to
>    act on hardware: they act on real boards.
> 4. Sub-agent briefs (builders, critics, reviewers) repeat this rule word
>    for word; a summary doesn't count.

**The code guard (#112, D020).** labctl run from a source tree
(`PYTHONPATH=src`, an editable install) refuses to upgrade the schema of
an existing database, or create its schema in an existing file, unless
the database's resolved path is inside a directory listed in
`LABCTL_ALLOW_DEV_MIGRATION` (`:`-separated; symlinks and hard links from
elsewhere don't count, and `/` or a relative entry allows nothing). It
fails with `refusing to upgrade database ...`, leaving the schema as it
was. Opening
a current database and creating a new one are unaffected, and installed
code (the production venv) migrates as always. `scripts/dev-scratch.sh`
sets the variable to its DIR and pytest allows its own temp directory, so
the only time to set it by hand is for a scratch database made some other
way: `LABCTL_ALLOW_DEV_MIGRATION="$DIR"`, never a directory that holds the
production database. The guard is a backstop, not a substitute for the
rule above: a non-editable install of a branch (`pip install .` into a
throwaway venv) is installed code, and the guard doesn't stop it.

**The scratch environment in one command.** `scripts/dev-scratch.sh [DIR]`
creates DIR (default: a new temporary directory) with a `config.yaml` whose
database, logs, generated files and serial device directory are inside DIR
and whose listening ports are one free block in 20000-32767 (web, MCP,
proxy and ser2net ranges, not overlapping), never 5000 or 8080, and
prints the shell lines to use it:

```bash
# Always this form: labctl runs only if the script ran and succeeded.
s="$(scripts/dev-scratch.sh)" && eval "$s" && labctl list    # new temp directory
s="$(scripts/dev-scratch.sh ~/labctl-scratch)" && eval "$s" && labctl list  # kept dir
s="$(scripts/dev-scratch.sh "$DIR")" && eval "$s" && labctl web --port "$LABCTL_SCRATCH_WEB_PORT"
s="$(scripts/dev-scratch.sh "$DIR")" && eval "$s" && labctl mcp --http "$LABCTL_SCRATCH_MCP_PORT"
```

| Line | Effect |
|------|--------|
| `unset LABCTL_DEV_DIR LABCTL_BASE_TCP_PORT ... LABCTL_PROXY_LOG_DIR` | Drops labctl's other environment overrides inherited from your shell, which would beat the config file |
| `LABCTL_CONFIG=DIR/config.yaml` | The config to load |
| `LABCTL_CONFIG_EXCLUSIVE=1` | Load only that file, as `-c` does: no fallback to `~/.config/labctl` or `/etc/labctl` |
| `LABCTL_SYSTEM_CONFIG=DIR/no-system-config.yaml` | A file that doesn't exist, in place of `/etc/labctl/config.yaml`, for code that skips `LABCTL_CONFIG` (as `tests/conftest.py` does) |
| `LABCTL_DATABASE_PATH=DIR/labctl.db` | Overrides a database path inherited from your environment |
| `LABCTL_ALLOW_DEV_MIGRATION=DIR` | Lets this checkout's labctl upgrade the schema of a database in DIR, and only there (replaces an inherited value; #112) |
| `LABCTL_RUNTIME_DIR=DIR/run` | Where scratch MCP servers record their build for `labctl mcp ps`, instead of `/run` (#138) |
| `LABCTL_SCRATCH_DIR`, `LABCTL_SCRATCH_WEB_PORT`, `LABCTL_SCRATCH_MCP_PORT` | The directory, and ports for `labctl web --port` and `labctl mcp --http` (they take ports as options, not from the config) |

- `labctl web` without `--port` binds 5000, the production port: always
  pass `--port "$LABCTL_SCRATCH_WEB_PORT"` (and `labctl mcp --http
  "$LABCTL_SCRATCH_MCP_PORT"`).
- Run on an existing DIR, it changes nothing and prints the same lines.
  It writes only inside DIR, refuses a `config.yaml` it did not write or
  that has been edited since (it reuses only the exact config it wrote, so
  no path or port can be moved back to production; don't edit it), and refuses `/etc/labctl` and
  `/var/lib/labctl` and your own `~/.config/labctl` (also as `TMPDIR`),
  a DIR with a `$` in it (labctl expands variables in paths), symlinks
  among the files the config names (`labctl.db`, `logs`, ...), and a
  database already present in a new DIR or with other hard links.
- Why that form: `s="$(...)" &&` checks the script's exit status, so
  labctl doesn't run when the script refuses, fails, is killed or isn't
  found (wrong directory, not executable). A bare `eval "$(...)"` is not
  enough: `eval` of empty output succeeds, and labctl would then run on
  the production config. Never split the chain with `;` or a new line
  either. (The script also prints `false` when it fails, as a second
  guard.)
- The exports last as long as the shell. An agent whose shell commands
  don't share environment variables (each Bash tool call is a new shell)
  evals in the same command as the labctl call, chained with `&&`:
  `s="$(scripts/dev-scratch.sh "$DIR")" && eval "$s" && labctl list`
  (it also clears inherited overrides, and stops if the script fails).
- `-c "$DIR/config.yaml"` on its own does not protect you: labctl applies
  environment overrides (`LABCTL_DATABASE_PATH`, `LABCTL_DEV_DIR`,
  `LABCTL_PROXY_*`, ...) after loading the file, so an inherited
  `LABCTL_DATABASE_PATH` still points at whatever it names. Use `-c` only
  in the script's environment, or after `unset` of every `LABCTL_*`
  variable (`env | grep ^LABCTL_` must show none but the script's). With
  `CliRunner`, pass `["-c", config_path, ...]` and clear the overrides:
  `env={name: None for name in os.environ if name.startswith("LABCTL_")}`
  (the script's `LABCTL_SYSTEM_CONFIG` must still be set before Python
  starts; see below).
- `LABCTL_SYSTEM_CONFIG` is read when labctl is imported: export it before
  starting Python, not from inside it.
- Before running anything, check: `echo "$LABCTL_CONFIG"` names the
  scratch config. If it is empty, stop.

### 1.3 Task Execution Flow

For each numbered sub-milestone item:

```
┌─────────────────────────────────────────────────────────────┐
│  1. Read and understand the requirement                      │
│  2. Design approach (document if non-trivial)               │
│  3. Implement with inline comments                          │
│  4. Write/update tests                                      │
│  5. Run tests - ALL must pass                               │
│  6. Update documentation                                    │
│  7. Update TODO status in IMPLEMENTATION.md                 │
│  8. Commit and push to the feature branch                   │
│  9. Open (or update) the PR and report completion to user   │
│  10. User reviews and merges                                │
└─────────────────────────────────────────────────────────────┘
```

### 1.4 Completion Criteria

A task is NOT complete until:

- ☐ Code is implemented and functional
- ☐ Unit tests written and passing
- ☐ Integration tests updated if applicable
- ☐ Inline code comments added for non-obvious logic
- ☐ IMPLEMENTATION.md TODO item marked with ✅
- ☐ CHANGELOG.md updated with change summary
- ☐ PR open with CI passing (the user approves by merging)

### 1.5 Web UI Freeze (pages, not the REST API)

The web UI pages (`src/labctl/web/views.py`, `templates/`, `static/`) are
frozen (D021). New features ship on the CLI and the MCP server. The REST
API (`src/labctl/web/api.py`) is not frozen: it stays available for
automation and integration, and a feature may add or extend an endpoint
when that helps a script or another system use it. REST parity with the
CLI is not required.

Allowed in the UI pages:
- bug fixes and security fixes;
- keeping existing pages working when the core changes
  under them (a renamed field, a changed manager signature);
- dependency and test upkeep.

Not allowed unless the user asks for it in the issue:
- new pages, views, forms, columns or badges;
- extending an existing page to show a new feature's data;
- layout or styling work that isn't fixing something broken.

An issue or spec that lists a web page or dashboard deliverable is out of
date on that point: build the CLI, MCP (and any REST) parts, and say in the
PR that the page part was skipped because of the freeze. Layout bugs already on main (#119)
are low priority. The likely next step is to replace the interface with a
read-only status page, which will need its own issue; the REST API stays
either way.

---

## 2. Testing Requirements

### 2.1 Test-Driven Development (Preferred)

When practical, write tests BEFORE implementation:

1. Write failing test that defines expected behavior
2. Implement minimum code to pass test
3. Refactor while keeping tests green

### 2.2 Test Coverage Requirements

| Component Type | Required Tests |
|----------------|----------------|
| Database operations | Unit tests for all CRUD operations |
| Business logic | Unit tests for all public functions |
| CLI commands | Integration tests for each command |
| REST API endpoints | Integration tests for each endpoint |
| Power controllers | Unit tests with mocked HTTP calls |
| Serial operations | Unit tests with mocked serial ports |

### 2.3 Test Execution

**Before ANY commit:**
```bash
# Run full test suite (in parallel, one worker per CPU)
pytest tests/ -n auto

# Check coverage against CI's floors
pytest tests/ -n auto --cov=labctl --cov-report=term-missing --cov-report=xml:coverage.xml
python scripts/check-coverage.py
```

**Coverage gate (#48):** CI fails, on every Python version it tests, when
total coverage is under 85% or `src/labctl/cli.py` is under 75%, compared
unrounded (74.6% fails, though coverage's table shows 75%). The floors are
set at the top of `scripts/check-coverage.py`: raise them as coverage
rises, and add tests rather than lower them.

`tests/conftest.py` keeps every test, and every process a test starts,
away from the machine's real config and database. Anything run outside
pytest is not covered: see 1.2.

**Tests MUST pass before:**
- Marking a TODO as ✅
- Pushing for review
- Moving to next sub-milestone

### 2.4 Test File Organization

```
tests/
├── conftest.py           # Shared fixtures (isolates config/DB from the host)
├── unit/                 # One file per module, e.g.
│   ├── test_database.py
│   ├── test_manager.py
│   ├── test_power.py
│   ├── test_actuator_runtime.py
│   ├── test_mcp_server.py
│   └── ...
├── integration/          # CLI and Flask app end to end, e.g.
│   ├── test_cli.py
│   ├── test_web.py
│   ├── test_pre_power_paths.py
│   └── ...
└── fixtures/             # Recorded device data, e.g.
    └── kasa_hs300_fw112.json
```

---

## 3. Version Control Practices

### 3.1 Commits, Pushes and Merges

The agent commits and pushes on a feature branch without asking. Merging is the user's call.

Workflow:
1. Agent works on a feature branch (never directly on `main`)
2. Agent commits as work completes, with tests, black/isort/flake8 passing
3. Agent pushes the branch and opens (or updates) a PR
4. Agent reports to the user: summary, files changed, test results, PR link
5. The user reviews and merges; the agent does not merge its own PR

### 3.2 Commit Granularity

Commit after completing each **numbered sub-milestone** (e.g., 1.1, 1.2, 1.3).

**Good commit scope:**
- One logical unit of work
- All related tests included
- Documentation updated

**Bad commit scope:**
- Multiple unrelated changes
- Incomplete feature
- Failing tests

### 3.3 Commit Message Format

```
<type>(<scope>): <short description>

<body - what and why>

Milestone: M<n>.<sub>
```

**Types:**
- `feat`: New feature
- `fix`: Bug fix
- `docs`: Documentation only
- `test`: Adding/updating tests
- `refactor`: Code change that neither fixes nor adds
- `chore`: Build, config, tooling changes

**Example:**
```
feat(cli): implement labctl ports command

Add CLI command to list all serial ports under /dev/lab/.
Displays device path, symlink name, and ser2net port if configured.

Milestone: M1.4
```

### 3.4 Branch Strategy

- `main` - stable, tested code only; changes arrive through PRs
- Feature branches - one per issue or change (agent works here)

```bash
git switch -c <type>/<short-name> origin/main
```

### 3.5 Push Policy

Push feature branches freely; CI must pass on the PR before it is merged.
Never push directly to `main` unless the user asks for it.

---

## 4. Documentation Requirements

### 4.1 Living Documents

These files MUST be kept current:

| File | Updated When |
|------|--------------|
| `IMPLEMENTATION.md` | TODO status changes |
| `CHANGELOG.md` | After each commit |
| `STATUS.md` | Session start/end, blockers found |
| `README.md` | User-facing features added |
| `docs/DECISIONS.md` | Design decisions change |

### 4.2 CHANGELOG.md Format

```markdown
# Changelog

## [Unreleased]

### Added
- labctl ports command for listing serial devices (M1.4)

### Changed
- Updated config loader to support environment variables (M1.5)

### Fixed
- Fixed ser2net config generation for ACM devices (M1.3)

## [0.1.0] - YYYY-MM-DD
...
```

### 4.3 STATUS.md Format

```markdown
# Project Status

## Current State
- **Milestone**: M1 - Foundation
- **Sub-task**: 1.4 - Basic CLI Structure
- **Status**: In Progress

## Last Session
- **Date**: YYYY-MM-DD
- **Completed**: 1.1, 1.2, 1.3
- **Commits**: abc1234, def5678

## Blockers
- None currently

## Notes
- Decided to use Click instead of argparse for CLI
- USB hub 2 has flaky port 3, avoid using
```

### 4.4 Inline Code Documentation

**Required comments:**
- Module docstrings explaining purpose
- Function docstrings with args/returns
- Non-obvious logic explanations
- TODO markers for known improvements
- FIXME markers for known issues

**Example:**
```python
"""
Serial port manager for lab controller.

Handles ser2net configuration generation and serial port discovery.
"""

def generate_ser2net_config(ports: List[SerialPort]) -> str:
    """
    Generate ser2net YAML configuration from port assignments.
    
    Args:
        ports: List of SerialPort objects with device paths and TCP ports
        
    Returns:
        YAML string suitable for /etc/ser2net.yaml
        
    Note:
        Requires ser2net 4.0+ for YAML config format
    """
    # TODO: Add support for custom serial options per port
    ...
```

### 4.5 Decision Log

For significant design decisions, document in `docs/DECISIONS.md`:

```markdown
# Decision Log

## D001: Use physical USB path for udev rules
- **Date**: YYYY-MM-DD
- **Context**: Need deterministic device naming
- **Options**: Serial number vs physical path
- **Decision**: Physical path
- **Rationale**: USB hubs lack serial numbers; path is intuitive
```

---

## 5. Error Handling and Recovery

### 5.1 When Tests Fail

1. **STOP** - Do not proceed to next task
2. Analyze failure - understand root cause
3. Fix the issue
4. Re-run full test suite
5. Only proceed when ALL tests pass

### 5.2 When Blocked

If unable to proceed due to:
- Missing information
- External dependency
- Design question
- Hardware issue

**Action:**
1. Document blocker in `STATUS.md`
2. Mark TODO as ⏸️ or ⏸️🔗
3. Report to user immediately
4. Suggest alternatives if possible
5. Move to next unblocked task if available

### 5.3 When Mistakes Are Made

If a bug is introduced or wrong approach taken:

1. **Do not hide it** - Report to user
2. Document what went wrong
3. Propose fix or rollback
4. Get user approval for recovery plan
5. Add test to prevent recurrence

---

## 6. Code Quality Standards

### 6.1 Style Guide

- Follow PEP 8 for Python code
- Use `black` for formatting (line length 88)
- Use `isort` for import ordering
- Use `flake8` for linting

```bash
# Before committing
black src/ tests/
isort src/ tests/
flake8 src/ tests/
```

### 6.2 Type Hints

All public functions MUST have type hints:

```python
def assign_port(sbc_name: str, port_type: str, device_path: str) -> bool:
    ...
```

MCP tool arguments: text is plain `str` (optional: `= ""`, never
`str | None`), booleans are `StrictBool` (D023). A test enforces it.

### 6.3 Error Handling

- Use specific exceptions, not bare `except:`
- Log errors with context
- Provide meaningful error messages to users
- Don't silently swallow errors

### 6.4 Security

- No hardcoded credentials
- No secrets in code or commits
- Validate all external input
- Use parameterized SQL queries

---

## 7. Communication Protocol

### 7.1 Progress Reporting

At natural checkpoints, report:
- What was just completed
- Current test status
- Next planned action
- Any concerns or questions

### 7.2 Reporting a PR

When a PR is ready for review, provide:

```
## Ready for review: <PR link>

**Sub-milestone**: 1.4 - Basic CLI Structure

**Changes**:
- Created src/labctl/cli.py with Click framework
- Implemented `labctl ports` command
- Implemented `labctl connect` command
- Added tests/integration/test_cli.py

**Files Modified**:
- src/labctl/cli.py (new)
- src/labctl/__init__.py (modified)
- tests/integration/test_cli.py (new)
- pyproject.toml (modified - added click dependency)
- IMPLEMENTATION.md (updated TODOs)
- CHANGELOG.md (updated)

**Test Results**:
- All 12 tests passing
- Coverage: 87%

**Commit**:
feat(cli): implement basic CLI structure with ports and connect commands

**CI**: passing
```

### 7.3 Asking Questions

When clarification is needed:
- Be specific about what's unclear
- Provide options if possible
- Explain impact of different choices
- Wait for response before proceeding

### 7.4 Session Handoff

At end of session or when stopping:

1. Update `STATUS.md` with current state
2. Note any in-progress work
3. List next steps
4. Commit and push the feature branch so the working tree is clean

---

## 8. Milestone Completion Checklist

Before declaring a milestone COMPLETE:

- ☐ All sub-milestone TODOs marked ✅
- ☐ All tests passing
- ☐ Documentation updated
- ☐ CHANGELOG updated
- ☐ Code reviewed with user
- ☐ All PRs merged
- ☐ User confirms milestone acceptance
- ☐ Create git tag: `git tag -a vM<n>.0 -m "Milestone <n> complete"`

---

## 9. File Modification Rules

### 9.1 Files Agent CAN Modify Freely

- Source code in `src/`
- Tests in `tests/`
- `CHANGELOG.md`
- `STATUS.md`
- `IMPLEMENTATION.md` (TODO status only)

### 9.2 Files Requiring Discussion First

- Design changes (record them in `docs/DECISIONS.md`)
- `pyproject.toml` (new dependencies)
- Configuration schemas
- Database schema changes
- Public API changes

### 9.3 Files Agent Should NOT Modify

- `.git/` directory
- The production config, database and services
  (`/etc/labctl/config.yaml`, `/var/lib/labctl/labctl.db`, ports 5000 and
  8080; see 1.2)
- User configuration files
- System files outside project
- Credentials or secrets

---

## 10. Tool Usage

### 10.1 Preferred Tools

| Task | Tool |
|------|------|
| Testing | pytest |
| Formatting | black |
| Import sorting | isort |
| Linting | flake8 |
| Type checking | mypy (optional) |
| Coverage | pytest-cov |

### 10.2 Commands Reference

```bash
# Run tests (in parallel, one worker per CPU)
pytest tests/ -n auto

# Run tests with coverage
pytest tests/ -n auto --cov=labctl --cov-report=term-missing

# Anything else that runs labctl code (CLI, servers, probes): scratch first (1.2)
# in this form, so labctl never runs if the script fails or isn't found
s="$(scripts/dev-scratch.sh "$DIR")" && eval "$s" && labctl list
s="$(scripts/dev-scratch.sh "$DIR")" && eval "$s" && labctl web --port "$LABCTL_SCRATCH_WEB_PORT"

# Format code
black src/ tests/
isort src/ tests/

# Lint
flake8 src/ tests/

# Git status
git status
git diff --stat

# Stage and commit (on a feature branch)
git add -A
git commit -m "message"
```

---

## 11. Hardware Claims (Exclusive Access)

When multiple agents work against the same lab hardware, use the claims
system to prevent collisions. See `docs/RESOLVED_SPEC_claims.md` for the full
design.

These commands and tools act on the production lab on purpose. Use them
only when the task is to act on hardware, not while developing labctl
itself (1.2, rule 3).

### 11.1 Agent Workflow

1. **Claim before multi-step operations:**
   ```
   labctl claim <sbc> --duration 30m --reason "GPU bringup"
   # or via MCP, for a fixed time:
   claim_sbc(sbc_name="...", duration_minutes=30, reason="...")
   # or via MCP, for as long as the session lasts (preferred for a task
   # of unknown length, or with long stretches off the board's tools):
   claim_sbc(sbc_name="...", hold="session", reason="...")
   ```
2. **Mutating operations are gated:** `power_on`, `serial_send`,
   `sdwire_update`, `flash_image`, `boot_test`, etc. return structured
   errors if another agent holds the claim.
3. **Heartbeat is automatic, but only from calls on the board:** each
   claimant call about the board (operating it, reading its console)
   extends a fixed claim by its duration. Work over SSH or on the host
   does not. A fixed claim lapses after a gap that long, and later calls
   on the board then run unprotected (#73). Use `hold="session"` for those
   tasks. Tool results carry a second content block with `claim_status`
   (`claim_expires_in`) for the boards they were about, and
   `claim_warnings` when a claim of
   yours is about to expire or has lapsed: act on those warnings.
4. **Release when done:** `labctl release <sbc>` or `release_sbc(...)`.
   Claims also auto-expire and are released when the MCP session exits.
5. **Check pending release requests:** if another agent needs the board,
   they'll call `request_sbc_release`; you'll see the notice on your
   next tool call.

### 11.2 Agent Name Convention

Declare a descriptive `agent_name` on first claim:
- `"jetson-gpu-agent"`, `"pi5-smp-dispatch"`, `"boot-test-runner"`
- Appears in `labctl status` and audit log
- Unnamed agents get `unnamed-<session-hash>` — functional but opaque

### 11.3 Duration Guidelines

| Workflow | Duration |
|----------|----------|
| Quick power cycle / flash | 5–15m |
| Build + deploy + boot test | 30m–1h |
| Overnight reliability run | 8–24h |

Max is configurable (default 24h). Calls on the board extend the
deadline automatically. When the length is hard to predict, or the task
spends long stretches off the board's tools, use `hold="session"`
instead. Over stdio the claim then ends with the session. Over HTTP it
expires `claims.session_timeout_minutes` (default 30) after your last
tool call.

---

## Summary: The Golden Rules

1. **Stay off production** - Outside pytest, labctl code runs only with a
   scratch config (`s="$(scripts/dev-scratch.sh)" && eval "$s" && labctl ...`),
   never on ports 5000 or 8080, no labctl MCP tools unless the task is hardware, and every
   sub-agent brief carries the rule in 1.2 word for word
2. **Test before you commit** - All tests must pass
3. **Document as you go** - Don't defer documentation
4. **Branch, push, PR** - Never merge your own PR; the user merges
5. **Update TODOs immediately** - Keep IMPLEMENTATION.md current
6. **Report blockers fast** - Don't spin on problems
7. **Small, focused commits** - One sub-milestone per commit
8. **Communicate clearly** - State what you did, what's next
9. **When in doubt, ask** - User oversight is a feature, not a bug
