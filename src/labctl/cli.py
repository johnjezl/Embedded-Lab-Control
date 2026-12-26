"""
Command-line interface for lab controller.

Provides commands for managing serial ports, connections, and lab resources.
"""

import concurrent.futures
import functools
import json
import logging
import os
import re
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import NoReturn

import click

from labctl import __version__, build_id
from labctl.actuators.runtime import DEFAULT_CYCLE_DELAY_SECONDS
from labctl.core import audit, timeutil
from labctl.core.config import Config, load_config
from labctl.core.custody import CUSTODY_RECORDED_ONLY
from labctl.core.manager import ResourceManager, get_manager
from labctl.core.models import (
    AddressType,
    ChangeCategory,
    Claim,
    DriverName,
    PlugType,
    PortType,
    Status,
)
from labctl.extras import is_missing, missing_extra_message
from labctl.power import PowerController, PowerState
from labctl.sdwire.controller import HASH_ALGORITHMS
from labctl.serial.ser2net import (
    Ser2NetPort,
    check_ser2net_config_writable,
    generate_ser2net_config,
    write_ser2net_config,
)

# Command aliases mapping
ALIASES = {
    "ls": "list",
    "rm": "remove",
    "delete": "remove",
    "show": "info",
    "on": "power on",
    "off": "power off",
}

STATUS_POWER_CACHE_TTL = 2.0
_status_power_cache: dict[tuple[str, str, int], tuple[float, str]] = {}
_status_power_cache_lock = threading.Lock()


class AliasedGroup(click.Group):
    """Custom Click group that supports command aliases."""

    def get_command(self, ctx: click.Context, cmd_name: str) -> click.Command | None:
        # First try the actual command
        cmd = click.Group.get_command(self, ctx, cmd_name)
        if cmd is not None:
            return cmd

        # Check for alias
        if cmd_name in ALIASES:
            actual_cmd = ALIASES[cmd_name]
            # Handle multi-word aliases (like "power on")
            if " " in actual_cmd:
                # For multi-word, we need to get the subcommand
                parts = actual_cmd.split()
                cmd = click.Group.get_command(self, ctx, parts[0])
                if cmd and isinstance(cmd, click.Group):
                    return cmd.get_command(ctx, parts[1])
            else:
                return click.Group.get_command(self, ctx, actual_cmd)

        return None

    def resolve_command(
        self, ctx: click.Context, args: list[str]
    ) -> tuple[str | None, click.Command | None, list[str]]:
        # Handle multi-word aliases before resolution
        if args and args[0] in ALIASES:
            alias = args[0]
            actual_cmd = ALIASES[alias]
            if " " in actual_cmd:
                # Replace alias with the actual command words
                parts = actual_cmd.split()
                args = parts + args[1:]

        return super().resolve_command(ctx, args)


def _stdin_is_tty() -> bool:
    try:
        return sys.stdin.isatty()
    except (AttributeError, ValueError):
        return False


def _confirm_or_require_yes(yes: bool, question: str, action: str) -> None:
    """Confirmation for the commands that delete records or act on every
    board: ask on a terminal; without one, refuse unless --yes, rather
    than read an answer from a pipe or act unasked."""
    if yes:
        return
    if not _stdin_is_tty():
        click.echo(
            f"Error: stdin is not a terminal, so labctl can't ask before it "
            f"{action}; pass --yes to go ahead without asking.",
            err=True,
        )
        sys.exit(1)
    click.confirm(question, abort=True)


_YES_REQUIRED_HELP = "Don't ask for confirmation (required when not on a terminal)."


def destructive_command(action: str, *, strict: bool = False):
    """Add ``--yes/-y`` and an interactive confirmation to a destructive command.

    Asks only when stdin is a terminal (D012, Phase 1 WS3), so callers
    without one (cron, CI, systemd, pipes, agents' tool calls) are not
    asked. A script started from an interactive shell inherits that
    terminal and *is* asked: such scripts should pass ``--yes``.
    ``--yes`` skips the question; so does ``--dry-run`` on commands that
    have it. With ``strict`` (commands that delete records), a caller
    without a terminal isn't asked either, but is refused unless it passes
    ``--yes``. Apply directly below the ``@group.command(...)`` line.
    """

    def decorator(f):
        @functools.wraps(f)
        def wrapper(*args, yes: bool = False, **kwargs):
            if strict and not yes and not kwargs.get("dry_run"):
                if not _stdin_is_tty():
                    click.echo(
                        "Error: stdin is not a terminal, so labctl can't ask "
                        f"before this ({action.lower()}); pass --yes to go "
                        "ahead without asking.",
                        err=True,
                    )
                    sys.exit(1)
            if not yes and not kwargs.get("dry_run") and _stdin_is_tty():
                # Refuse a claimed board before asking, not after (D013).
                precheck = getattr(f, "_claim_precheck", None)
                if precheck is not None:
                    precheck(kwargs)
                # Identity checks: `0 in (None, False, ())` is True in Python
                # (0 == False), which would hide e.g. channel=0 or delay=0.
                shown = ", ".join(
                    f"{k}={v}"
                    for k, v in kwargs.items()
                    if k != "dry_run" and v is not None and v is not False and v != ()
                )
                suffix = f" ({shown})" if shown else ""
                click.confirm(f"{action}{suffix}. Continue?", abort=True)
            return f(*args, **kwargs)

        return click.option(
            "--yes",
            "-y",
            is_flag=True,
            help=(
                _YES_REQUIRED_HELP
                if strict
                else "Don't ask for confirmation (it is only asked on a terminal)."
            ),
        )(wrapper)

    return decorator


def _get_manager(ctx: click.Context) -> ResourceManager:
    """Get or create resource manager from context."""
    if "manager" not in ctx.obj:
        from labctl.core.database import DatabaseRefusedError

        config: Config = ctx.obj["config"]
        try:
            ctx.obj["manager"] = get_manager(
                config.database_path,
                timeout_seconds=config.database.timeout_seconds,
                base_tcp_port=config.serial.base_tcp_port,
            )
        except DatabaseRefusedError as e:
            raise click.ClickException(str(e)) from e
    return ctx.obj["manager"]


# --- Claim checks (D013) ---

override_claim_option = click.option(
    "--override-claim",
    is_flag=True,
    help="Act even if another user has claimed the board "
    "(recorded in the activity log).",
)


def _cli_claim_actor():
    """The CLI has the database and the hardware in reach, so it acts as an
    operator: it may override another user's claim, but only when asked
    to (``--override-claim``). It has no login, so a claim counts as its
    own only when made from the CLI by the same user on this host."""
    from labctl.core.models import ClaimActor

    return ClaimActor(session_id=_cli_session_id(), operator=True)


def _holder(claim) -> str:
    return claim.agent_name or "unknown"


def _record_cli_refusal(sbc_name: str, claim) -> None:
    """Record that this command was refused (or skipped ``sbc_name``)
    over someone else's ``claim`` (#60)."""
    ctx = click.get_current_context(silent=True)
    if ctx is None or ctx.obj is None or "config" not in ctx.obj:
        return
    if ctx.params.get("dry_run"):
        return  # a dry run only looks
    _get_manager(ctx).record_claim_refusal(
        sbc_name, "claimed", claim=claim, attempted=_labctl_command(ctx)
    )


def _labctl_command(ctx: click.Context) -> str:
    """ "labctl power off", whatever the program was invoked as."""
    return " ".join(["labctl", *ctx.command_path.split(" ")[1:]])


def _refuse_claimed(sbc_name: str, claim, *, override_hint: bool = True) -> None:
    """Exit with an error naming the claim that stops a change to
    ``sbc_name``; the claim may be on a board sharing its hardware. Every
    CLI claim refusal ends here (the pre-prompt check too), so it is
    recorded here (#60); checks that only look return the claim instead."""
    _record_cli_refusal(sbc_name, claim)
    holder_board = claim.sbc_name or sbc_name
    shared = (
        f" (it shares hardware with '{sbc_name}')" if holder_board != sbc_name else ""
    )
    if not claim.is_active:
        # Past its deadline, inside the grace period: only its holder may
        # re-claim it, and release requests only act on active claims.
        click.echo(
            f"Error: '{holder_board}' was claimed by '{_holder(claim)}'; the "
            f"claim has expired but is in its grace period{shared}. Retry "
            "once the grace period ends.",
            err=True,
        )
        sys.exit(1)
    remaining = (
        int(claim.time_remaining.total_seconds())
        if claim.time_remaining is not None
        else 0
    )
    hint = f"Ask for it with 'labctl request-release {holder_board} -r REASON'"
    if override_hint:
        hint += ", or rerun with --override-claim"
        if click.get_current_context().obj["config"].claims.enabled:
            hint += " (recorded in the activity log)"
    else:
        hint += f" or take it with 'labctl force-release {holder_board} -r REASON'"
    click.echo(
        f"Error: '{holder_board}' is claimed by '{_holder(claim)}' "
        f"({_format_remaining(remaining)} remaining){shared}. {hint}.",
        err=True,
    )
    sys.exit(1)


def _cli_claim_conflict(
    ctx: click.Context,
    sbc_name: str,
    *,
    override: bool = False,
    shared: bool = True,
    direct: bool = True,
    probe: bool = False,
):
    """The claim that stops this CLI user changing ``sbc_name``, or None.

    None also when the user holds the claim (it is heartbeated), when
    ``override`` is set (the override is recorded in the activity log),
    when claims are disabled and when the board doesn't exist (the
    command reports that). ``shared`` also checks the boards sharing
    ``sbc_name``'s hardware; ``direct=False`` is for a board a command
    reaches only through shared hardware (no heartbeat, no sharers).
    ``probe`` checks without side effects: nothing is heartbeated and
    ``override`` is ignored, so the conflict is returned. The CLI doesn't
    apply ``claims.require_claim`` (MCP and REST only).
    """
    config: Config = ctx.obj["config"]
    if not config.claims.enabled:
        return None
    from labctl.core.models import ClaimConflict, UnknownSBCError

    try:
        _get_manager(ctx).check_claim(
            sbc_name,
            _cli_claim_actor(),
            override=override and not probe,
            include_shared=direct and shared,
            heartbeat=direct and not probe,
        )
    except UnknownSBCError:
        return None
    except ClaimConflict as exc:
        return exc.claim
    return None


def _check_claim_cli(
    ctx: click.Context,
    sbc_name: str,
    override: bool = False,
    *,
    shared: bool = True,
    direct: bool = True,
    for_sbc: str | None = None,
    probe: bool = False,
):
    """Exit unless this CLI user may change ``sbc_name`` (see
    _cli_claim_conflict). ``for_sbc`` names the board the command is
    about when ``sbc_name`` is one sharing its hardware. A ``probe`` with
    ``override`` doesn't exit and returns every claim the override would
    act on (empty otherwise)."""
    if probe and override:
        return _all_conflicts(ctx, sbc_name, shared=shared, direct=direct)
    if override:
        # Say whose claims this acts on, unless the confirmation question
        # already named them (--yes, no terminal, a command that doesn't
        # ask, or a claim made while the question was waiting). Their ids
        # are kept in ctx.obj["overridden_claims"] for a command that
        # rechecks claims later (boot-test).
        conflicts = _all_conflicts(ctx, sbc_name, shared=shared, direct=direct)
        _announce_override(conflicts, "Overriding")
        ctx.obj.setdefault("overridden_claims", set()).update(c.id for c in conflicts)
    claim = _cli_claim_conflict(
        ctx, sbc_name, override=override, shared=shared, direct=direct, probe=probe
    )
    if claim is not None:
        _refuse_claimed(for_sbc or sbc_name, claim)
    return []


def _all_conflicts(
    ctx: click.Context, sbc_name: str, *, shared: bool = True, direct: bool = True
) -> list:
    """Every other user's active claim that changing ``sbc_name`` would
    override: its own and (with ``shared``/``direct``) those on boards
    sharing its hardware. No side effects."""
    if not ctx.obj["config"].claims.enabled:
        return []
    from labctl.core.models import UnknownSBCError

    manager = _get_manager(ctx)
    actor = _cli_claim_actor()
    names = [sbc_name]
    if direct and shared:
        names += manager.sbcs_sharing_hardware_with(sbc_name)
    found = []
    for name in names:
        try:
            claim = manager.get_active_claim(name)
        except UnknownSBCError:
            continue
        if claim is not None and not actor.holds(claim):
            found.append(claim)
    return found


def _check_claims_of_cli(
    ctx: click.Context,
    sbc_names,
    override: bool = False,
    *,
    for_sbc: str | None = None,
    probe: bool = False,
):
    """Exit if someone else claims one of these boards, which a command on
    ``for_sbc`` (if any) reaches through shared hardware. A ``probe`` with
    ``override`` returns the claims it would override."""
    found = []
    for name in sorted(n for n in sbc_names if n and n != for_sbc):
        found += _check_claim_cli(
            ctx, name, override, direct=False, for_sbc=for_sbc, probe=probe
        )
    return found


def _port_assign_claim_check(
    ctx: click.Context,
    sbc_name: str,
    override: bool = False,
    *,
    device_path: str,
    serial_device_id: int | None = None,
    probe: bool = False,
):
    """The claim checks before saving a serial port of ``sbc_name`` (`port
    assign`, `ser2net generate --install`): other users' claims on boards
    sharing its console device, then on the board itself.

    By default, exits on a conflict, or with ``override`` announces the
    override and records it in the activity log; returns None. With
    ``probe``, returns the first conflicting claim (or None) instead, with
    no exit, override, record or heartbeat.
    """
    if not probe:
        _check_shared_hardware_cli(
            ctx,
            sbc_name,
            override,
            serial_device_path=device_path,
            serial_device_id=serial_device_id,
        )
        _check_claim_cli(ctx, sbc_name, override, shared=False)
        return None
    others = _get_manager(ctx).sbcs_sharing_hardware(
        serial_device_path=device_path, serial_device_id=serial_device_id
    )
    for name in sorted(n for n in others if n and n != sbc_name):
        claim = _cli_claim_conflict(ctx, name, direct=False, probe=True)
        if claim is not None:
            return claim
    return _cli_claim_conflict(ctx, sbc_name, shared=False, probe=True)


def _check_shared_hardware_cli(
    ctx: click.Context,
    sbc_name: str | None,
    override: bool = False,
    *,
    probe: bool = False,
    **hardware,
):
    """Before wiring hardware to ``sbc_name``, claim-check the boards that
    already have it, so a claimed board's plug, SDWire or console can't be
    driven through another board. ``hardware`` is passed to
    ResourceManager.sbcs_sharing_hardware."""
    if not ctx.obj["config"].claims.enabled:
        return []
    others = _get_manager(ctx).sbcs_sharing_hardware(**hardware)
    return _check_claims_of_cli(ctx, others, override, for_sbc=sbc_name, probe=probe)


def _check_bound_claims_cli(
    ctx: click.Context,
    channel_ids: set,
    override: bool = False,
    *,
    same_device: bool = True,
    for_sbc: str | None = None,
    probe: bool = False,
):
    """Claim-check every board bound to one of these actuator channels (a
    relay wired to a board's reset or power is part of that board).
    ``same_device`` also covers other actuator records for the same relay
    board (needed when driving a channel, not when deleting a record)."""
    if not ctx.obj["config"].claims.enabled:
        return []
    names = _get_manager(ctx).sbcs_bound_to_channels(
        channel_ids, same_device=same_device
    )
    return _check_claims_of_cli(ctx, names, override, for_sbc=for_sbc, probe=probe)


def _announce_override(claims, prefix: str = "This overrides") -> None:
    """Say whose claims an override acts on (before the confirmation
    question, in a dry run, or as it acts), each claim once per command."""
    announced = click.get_current_context().obj.setdefault("announced_claims", set())
    for claim in claims or ():
        if claim.id in announced:
            continue
        announced.add(claim.id)
        click.echo(f"{prefix} '{_holder(claim)}'s claim on '{claim.sbc_name}'.")


def claim_checked(
    sbc_arg: str = "sbc_name", *, shared: bool = True, resolve=None, check=None
):
    """Add ``--override-claim`` to a command that changes a board, and
    refuse when another user has claimed it (D013).

    ``sbc_arg`` names the parameter holding the board; ``resolve(ctx,
    value)`` maps it to a board name (or None: nothing to check) when
    it holds something else, like a port alias. ``shared=False`` is for
    commands that only change the board's own records, so boards sharing
    its hardware don't matter. ``check(ctx, kwargs, override, probe)``
    replaces all that for commands that aren't about one board.

    Apply below ``@destructive_command``, so a refusal comes before the
    confirmation question and the override is recorded only once the
    user has said yes. With ``--dry-run`` the check changes nothing and
    an override is reported, not recorded.
    """

    def decorator(f):
        def run(ctx, kwargs, override, probe):
            if check is not None:
                return check(ctx, kwargs, override, probe)
            name = kwargs.get(sbc_arg)
            if name is not None and resolve is not None:
                name = resolve(ctx, name)
            if name is None:
                return []
            return _check_claim_cli(ctx, name, override, shared=shared, probe=probe)

        @functools.wraps(f)
        def wrapper(*args, override_claim: bool = False, **kwargs):
            ctx = click.get_current_context()
            claims = run(ctx, kwargs, override_claim, bool(kwargs.get("dry_run")))
            # Non-empty only for a dry run with --override-claim.
            _announce_override(claims, "Dry run: would override")
            return f(*args, **kwargs)

        def precheck(kwargs):
            claims = run(
                click.get_current_context(),
                kwargs,
                kwargs.get("override_claim", False),
                True,
            )
            _announce_override(claims)  # --override-claim: say so first

        wrapper._claim_precheck = precheck
        return override_claim_option(wrapper)

    return decorator


def _port_sbc_name(ctx: click.Context, port_name: str) -> str | None:
    """The board a serial port alias (or board name) belongs to, if any."""
    from labctl.serial.capture import resolve_port

    manager = _get_manager(ctx)
    try:
        port = resolve_port(manager, port_name)
    except ValueError:
        return None  # the command reports it
    sbc = manager.get_sbc(port.sbc_id) if port.sbc_id else None
    return sbc.name if sbc else None


def _status_power_cache_key(plug) -> tuple[str, str, int]:
    """Build a stable cache key for power status lookups."""
    plug_type = getattr(plug.plug_type, "value", str(plug.plug_type))
    return (plug_type, plug.address, plug.plug_index)


def _get_cached_status_power(plug, ttl: float = STATUS_POWER_CACHE_TTL) -> str | None:
    """Return a recent cached power display value if still fresh."""
    key = _status_power_cache_key(plug)
    now = time.monotonic()
    with _status_power_cache_lock:
        cached = _status_power_cache.get(key)
        if cached is None:
            return None
        cached_at, power = cached
        if now - cached_at > ttl:
            _status_power_cache.pop(key, None)
            return None
        return power


def _store_cached_status_power(plug, power: str) -> str:
    """Store a power display value and return it unchanged."""
    key = _status_power_cache_key(plug)
    with _status_power_cache_lock:
        _status_power_cache[key] = (time.monotonic(), power)
    return power


def _probe_status_power(plug, reset: str) -> str:
    """Fetch one power state, using a short cache to limit repeat probes."""
    cached = _get_cached_status_power(plug)
    if cached is not None:
        return cached

    try:
        controller = PowerController.from_plug(plug)
        state = controller.get_state()
        if state == PowerState.ON:
            power = f"\033[32mON{reset}"
        elif state == PowerState.OFF:
            power = f"\033[31mOFF{reset}"
        else:
            power = "?"
    except Exception:
        power = "err"

    return _store_cached_status_power(plug, power)


def _collect_status_power_states(sbcs, reset: str) -> dict[str, str]:
    """Resolve power states for all SBCs concurrently."""
    power_by_sbc = {sbc.name: "-" for sbc in sbcs}
    power_targets = [(sbc.name, sbc.power_plug) for sbc in sbcs if sbc.power_plug]
    if not power_targets:
        return power_by_sbc

    max_workers = min(len(power_targets), 16)
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
        future_map = {
            executor.submit(_probe_status_power, plug, reset): sbc_name
            for sbc_name, plug in power_targets
        }
        for future in concurrent.futures.as_completed(future_map):
            power_by_sbc[future_map[future]] = future.result()

    return power_by_sbc


# Default staleness floor for `--fast`. The actual threshold is
# computed from config (2 × power_check_interval); this constant is the
# fallback when no config is available.
STATUS_FAST_STALE_SECONDS = 120

# Floor + default of every power cycle when an SBC has no stored delay
# (the runtime's value; one rule on every surface).
DEFAULT_POWER_CYCLE_DELAY_SECONDS = DEFAULT_CYCLE_DELAY_SECONDS


def _status_fast_stale_threshold(config) -> int:
    """Compute the dim-threshold from config: 2 × power_check_interval."""
    try:
        return max(
            STATUS_FAST_STALE_SECONDS, 2 * int(config.health.power_check_interval)
        )
    except (AttributeError, TypeError, ValueError):
        return STATUS_FAST_STALE_SECONDS


def _cached_status_power_states(
    sbcs, reset: str, stale_threshold: int = STATUS_FAST_STALE_SECONDS
) -> dict[str, str]:
    """Read the daemon-cached power state for each SBC. Never probes the network.

    Returns a display string per SBC name:
      - "-"           SBC has no power plug, or no observation yet
      - colored ON    fresh observation (≤ stale_threshold ago)
      - colored OFF   fresh observation
      - "?"           fresh "unknown" observation
      - dimmed copy   reading older than the staleness threshold
    """

    GREEN = "\033[32m"
    RED = "\033[31m"
    DIM = "\033[2m"

    def render(state, age_seconds):
        # Pick the base label and color.
        s = (state or "").lower()
        if s == "on":
            base = f"{GREEN}ON{reset}"
        elif s == "off":
            base = f"{RED}OFF{reset}"
        else:
            base = "?"
        if age_seconds is not None and age_seconds > stale_threshold:
            return f"{DIM}{base}{reset}"
        return base

    out: dict[str, str] = {}
    # last_power_at is stored UTC; parsed and compared as aware UTC (#65).
    now = timeutil.now()
    for sbc in sbcs:
        if not sbc.power_plug:
            out[sbc.name] = "-"
            continue
        state = sbc.last_power_state
        ts = timeutil.from_db(sbc.last_power_at)
        if state is None or ts is None:
            out[sbc.name] = "-"
            continue
        age = max(0, int((now - ts).total_seconds()))
        out[sbc.name] = render(state, age)
    return out


def _display_recent_activity(manager, *, limit: int = 5) -> None:
    """Print a compact tail of the most recent audit_log entries.

    Used by `labctl status` to give an at-a-glance recent-actions view.
    Silently no-ops only on a missing/incompatible audit_log table
    (pre-v5 DBs); other errors propagate so real bugs aren't masked.
    """
    import sqlite3

    sql = (
        # SELECT *: a database not yet migrated to v13 has no agent column.
        "SELECT * FROM audit_log ORDER BY id DESC LIMIT ?"
    )
    try:
        rows = list(manager.db.execute(sql, (int(limit),)))
    except sqlite3.OperationalError:
        return
    if not rows:
        return

    click.echo()
    click.echo(f"Recent activity (last {len(rows)}):")
    for row in reversed(rows):  # show oldest first so newest is closest to prompt
        click.echo("  " + _format_activity_row(row, compact=True))


def _sdwire_off_refusal_cli(sbc_name: str, check, *, read: bool = False) -> str:
    """The CLI's wording of a failed power_guard.BoardOffCheck. ``read``
    words the hint for ``sdwire ls``/``cat``/``info``."""
    from labctl.sdwire.power_guard import POWERED_ON, board_off_problem_text

    if check.problem == POWERED_ON:
        advice = "Power off before switching SD to host mode."
    elif read:
        advice = (
            "Once you've made sure the board is off, rerun with --force, or "
            f"switch the card with `labctl sdwire host {sbc_name} --force` and "
            "read it there."
        )
    else:
        advice = "Make sure the board is off first."
    return (
        f"Error: {board_off_problem_text(sbc_name, check)}. {advice}"
        "\nUse --force to override (risks SD card corruption)."
    )


def _sdwire_host_switch_guard_cli(
    sbc_name: str, sbc, force: bool = False
) -> str | None:
    """Refuse `sdwire host` unless the board's plug reports it OFF
    (power_guard.check_board_off: no plug, a plug that can't be read, or
    another state refuse too, as in the MCP tools); --force skips it."""
    if force:
        return None
    from labctl.sdwire.power_guard import check_board_off

    check = check_board_off(sbc)
    return None if check.is_off else _sdwire_off_refusal_cli(sbc_name, check)


def _sdwire_read_needs_switch(sbc_name: str, sbc, ctrl, force: bool) -> bool:
    """How ``sdwire ls``/``cat``/``info`` reach the card
    (power_guard.read_access, shared with the MCP read tools): a card on
    the host is read in place; otherwise it is switched to the host and
    back only when the board is confirmed off (or --force). Exits with the
    refusal."""
    from labctl.sdwire.power_guard import read_access

    needs_switch, check = read_access(sbc, ctrl, force=force)
    if check is not None:
        click.echo(_sdwire_off_refusal_cli(sbc_name, check, read=True), err=True)
        sys.exit(1)
    return needs_switch


class _CliState(dict):
    """ctx.obj for the CLI: refuses to hand a command a named config that
    didn't load (main() sets ``config_error``), at the point of use."""

    config_error: str | None = None

    def _check(self, key):
        if key == "config" and self.config_error:
            raise click.ClickException(self.config_error)

    def __getitem__(self, key):
        self._check(key)
        return super().__getitem__(key)

    def get(self, key, default=None):
        self._check(key)
        return super().get(key, default)


@click.group(cls=AliasedGroup)
@click.version_option(version=__version__, prog_name="labctl")
@click.option("-v", "--verbose", is_flag=True, help="Enable verbose output")
@click.option("-q", "--quiet", is_flag=True, help="Suppress non-essential output")
@click.option(
    "-c",
    "--config",
    "config_path",
    type=click.Path(exists=True, path_type=Path),
    help="Path to config file",
)
@click.option(
    "--delay",
    "-d",
    type=float,
    default=0,
    help="Delay in seconds before executing the command",
)
@click.pass_context
def main(
    ctx: click.Context,
    verbose: bool,
    quiet: bool,
    config_path: Path | None,
    delay: float,
) -> None:
    """Lab Controller - Manage embedded development lab resources.

    \b
    Aliases:
      ls     -> list
      rm     -> remove
      delete -> remove
      show   -> info
      on     -> power on
      off    -> power off
    """
    from labctl.core import audit

    # For the whole invocation, and undone when it ends (click closes the
    # context): a caller that runs labctl in-process (CliRunner, a test)
    # doesn't go on acting as cli:<user>, which would also become the
    # custody identity of its later claims (ResourceManager.claim_sbc).
    ctx.with_resource(audit.activity_context(f"cli:{_cli_user()}", "cli"))

    ctx.obj = _CliState(ctx.obj or {})
    ctx.obj["verbose"] = verbose
    ctx.obj["quiet"] = quiet
    ctx.obj["config_path"] = config_path
    config = load_config(config_path)
    ctx.obj["config"] = config
    # Fail closed on a named config (-c or LABCTL_CONFIG, exclusive or not)
    # that doesn't load (YAML error, invalid value): running on built-in
    # defaults would mean another database and, for `web`, no login. The
    # refusal happens when a command reads ctx.obj["config"], so commands
    # that don't use it (user generate-key / hash-password / add,
    # completion, --help, and `mcp`, which reports this itself) still run.
    if (config_path or os.environ.get("LABCTL_CONFIG")) and config.load_errors:
        ctx.obj.config_error = "config not loaded: " + "; ".join(config.load_errors)

    # Initialize logging
    log_level = config.log_level.upper()
    if verbose:
        log_level = "DEBUG"
    elif quiet:
        log_level = "WARNING"
    logging.basicConfig(
        level=getattr(logging, log_level, logging.INFO),
        format="%(asctime)s %(name)s [%(levelname)s] %(message)s",
        stream=sys.stderr,
    )

    if delay > 0:
        import time

        if not quiet:
            click.echo(f"Waiting {delay}s...")
        time.sleep(delay)


# USB serial adapters the kernel names directly; `ports --all` lists the
# ones no lab symlink points at.
_RAW_SERIAL_GLOBS = ("/dev/ttyUSB*", "/dev/ttyACM*")


def _unlinked_serial_devices(linked_targets: set[str]) -> list[str]:
    import glob

    found = set()
    for pattern in _RAW_SERIAL_GLOBS:
        found.update(glob.glob(pattern))
    return sorted(d for d in found if os.path.realpath(d) not in linked_targets)


@main.command("ports")
@click.option(
    "--all",
    "-a",
    "show_all",
    is_flag=True,
    help=(
        "Also list USB serial devices (/dev/ttyUSB*, /dev/ttyACM*) that no "
        "lab symlink points at"
    ),
)
@click.pass_context
def ports_cmd(ctx: click.Context, show_all: bool) -> None:
    """List available serial ports (the symlinks in serial.dev_dir)."""
    verbose = ctx.obj.get("verbose", False)
    config: Config = ctx.obj["config"]
    dev_dir = config.serial.dev_dir

    # Get /dev/lab/ symlinks
    lab_ports = []
    if dev_dir.exists():
        for entry in sorted(dev_dir.iterdir()):
            if entry.is_symlink():
                target = os.readlink(entry)
                # Resolve relative symlinks
                if not target.startswith("/"):
                    target = str((entry.parent / target).resolve())
                lab_ports.append(
                    {
                        "name": entry.name,
                        "path": str(entry),
                        "target": target,
                        "tcp_port": _get_tcp_port(entry.name, config),
                    }
                )

    others = (
        _unlinked_serial_devices({os.path.realpath(p["target"]) for p in lab_ports})
        if show_all
        else []
    )

    if not lab_ports:
        click.echo(f"No ports configured in {dev_dir}/")
        if verbose:
            click.echo("Run 'labctl serial discover' to find connected devices")
    else:
        # Print table header
        click.echo(f"{'NAME':<20} {'DEVICE':<15} {'TCP PORT':<10}")
        click.echo("-" * 45)

        for port in lab_ports:
            tcp = port["tcp_port"] or "-"
            click.echo(f"{port['name']:<20} {port['target']:<15} {tcp:<10}")

        if verbose:
            click.echo(f"\n{len(lab_ports)} port(s) configured")

    if show_all:
        if others:
            click.echo(f"\nOther serial devices (no link in {dev_dir}/):")
            for device in others:
                click.echo(f"  {device}")
        else:
            click.echo("\nNo other USB serial devices found.")


def _get_tcp_port(port_name: str, config: Config) -> int | None:
    """Look up TCP port for a named port from ser2net config."""
    ser2net_config = config.ser2net.config_file
    if not ser2net_config.exists():
        return None

    try:
        content = ser2net_config.read_text()
        # Simple parsing: look for connection name and extract port
        # Format: connection: &name ... accepter: tcp,localhost,PORT
        in_connection = False
        for line in content.splitlines():
            if f"connection: &{port_name}" in line:
                in_connection = True
            elif in_connection and "accepter:" in line:
                # Extract port number from "tcp,localhost,4001" or "tcp,4001"
                parts = line.split(",")
                for part in parts:
                    part = part.strip()
                    if part.isdigit():
                        return int(part)
                in_connection = False
            elif in_connection and line.startswith("connection:"):
                in_connection = False
    except Exception:
        pass

    return None


@main.command("connect")
@click.argument("port_name")
@click.option("--baud", "-b", type=int, help="Baud rate (ignored for TCP)")
@click.pass_context
def connect_cmd(ctx: click.Context, port_name: str, baud: int | None) -> None:
    """Connect to a serial port console.

    PORT_NAME can be a port alias, SBC name, device name (e.g., 'port-1'),
    or full path (e.g., '/dev/lab/port-1').
    """
    verbose = ctx.obj.get("verbose", False)
    config: Config = ctx.obj["config"]
    dev_dir = config.serial.dev_dir
    manager = _get_manager(ctx)

    # 1. Try alias lookup from database
    port = manager.get_serial_port_by_alias(port_name)
    if port and port.tcp_port:
        blocked = _find_proxy_blocking_sbc(manager, config, port=port)
        if blocked:
            _refuse_when_proxy_active(blocked[0], blocked[1], "connect")
        if verbose:
            click.echo(
                f"Connecting to alias '{port_name}' via TCP port {port.tcp_port}..."
            )
        _connect_tcp("localhost", port.tcp_port)
        return

    # 2. Try SBC name lookup (use console port)
    sbc = manager.get_sbc_by_name(port_name)
    if sbc and sbc.console_port and sbc.console_port.tcp_port:
        blocked = _find_proxy_blocking_sbc(manager, config, sbc_name=sbc.name)
        if blocked:
            _refuse_when_proxy_active(blocked[0], blocked[1], "connect")
        if verbose:
            click.echo(
                f"Connecting to {port_name} console via TCP port "
                f"{sbc.console_port.tcp_port}..."
            )
        _connect_tcp("localhost", sbc.console_port.tcp_port)
        return

    # 3. Fall back to filesystem path resolution
    if port_name.startswith("/"):
        port_path = Path(port_name)
        port_name = port_path.name
    else:
        port_path = dev_dir / port_name

    if not port_path.exists():
        click.echo(f"Error: Port not found: {port_path}", err=True)
        click.echo("Tip: Use a port alias, SBC name, or device path.")
        sys.exit(1)

    # Look up TCP port from ser2net config
    tcp_port = _get_tcp_port(port_name, config)

    if tcp_port and config.ser2net.enabled:
        blocked = _find_proxy_blocking_sbc(manager, config, port_path=port_path)
        if blocked:
            _refuse_when_proxy_active(blocked[0], blocked[1], "connect")
        if verbose:
            click.echo(f"Connecting to {port_name} via TCP port {tcp_port}...")
        _connect_tcp("localhost", tcp_port)
    else:
        blocked = _find_proxy_blocking_sbc(manager, config, port_path=port_path)
        if blocked:
            _refuse_when_proxy_active(blocked[0], blocked[1], "connect")
        if verbose:
            click.echo(f"Connecting directly to {port_path}...")
        _connect_direct(port_path, baud or config.serial.default_baud)


# Escape sequence for the interactive TCP console: Ctrl+] (matches nc).
# Press Ctrl+] then 'q' / Ctrl+\ to exit, Ctrl+] then Ctrl+] to send a literal.
TCP_ESCAPE_CHAR = b"\x1d"  # ASCII 29 = Ctrl+]
TCP_EXIT_CHARS = (b"q", b"Q", b"\x1c")  # 'q', 'Q', or Ctrl+\


def _process_keystrokes(data: bytes, in_escape: bool) -> tuple[bytes, bool, bool]:
    """Drive the Ctrl+] escape state machine across a chunk of input.

    Returns ``(bytes_to_send_upstream, new_in_escape_state, should_exit)``.

    Rules:
      - Ctrl+] then 'q'/'Q'/Ctrl+\\  → exit (rest of chunk dropped).
      - Ctrl+] then Ctrl+]            → forward one literal Ctrl+].
      - Ctrl+] then any other byte X  → forward Ctrl+] then X.
      - Trailing Ctrl+] in a chunk    → set in_escape=True for the next chunk.
    """
    out = bytearray()
    i = 0
    while i < len(data):
        byte = data[i : i + 1]
        if in_escape:
            in_escape = False
            if byte in TCP_EXIT_CHARS:
                return bytes(out), False, True
            if byte == TCP_ESCAPE_CHAR:
                out.extend(TCP_ESCAPE_CHAR)
            else:
                out.extend(TCP_ESCAPE_CHAR + byte)
            i += 1
            continue
        if byte == TCP_ESCAPE_CHAR:
            in_escape = True
            i += 1
            continue
        out.extend(byte)
        i += 1
    return bytes(out), in_escape, False


def _connect_tcp(host: str, port: int) -> None:
    """Connect to serial console via TCP.

    On an interactive TTY, runs a native raw-mode loop so each keystroke
    is forwarded immediately — required for boot menus with short
    timeouts (~3s). When stdin is piped or redirected, falls back to
    `nc`/`telnet` so non-interactive use still works.
    """
    if sys.stdin.isatty() and sys.stdout.isatty():
        _connect_tcp_raw(host, port)
        return
    _connect_tcp_subprocess(host, port)


def _connect_tcp_subprocess(host: str, port: int) -> None:
    """Fallback for non-TTY stdin: shell out to nc, then telnet."""
    click.echo(f"Connecting to {host}:{port}...")
    click.echo("Press Ctrl+] then 'q' to disconnect (nc) or Ctrl+C to exit")
    click.echo("-" * 40)

    try:
        subprocess.run(["nc", host, str(port)], check=False)
    except FileNotFoundError:
        try:
            subprocess.run(["telnet", host, str(port)], check=False)
        except FileNotFoundError:
            click.echo("Error: Neither 'nc' nor 'telnet' found", err=True)
            click.echo("Install with: sudo apt install netcat-openbsd", err=True)
            sys.exit(1)


def _connect_tcp_raw(host: str, port: int) -> None:
    """Interactive raw-mode TCP serial console (picocom-equivalent UX)."""
    import select
    import socket
    import termios
    import tty

    click.echo(f"Connecting to {host}:{port}...")
    click.echo("Escape: Ctrl+] then 'q' to disconnect")
    click.echo("-" * 40)

    try:
        sock = socket.create_connection((host, port), timeout=5.0)
    except OSError as e:
        click.echo(f"Error connecting to {host}:{port}: {e}", err=True)
        sys.exit(1)

    sock.settimeout(None)
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except OSError:
        pass  # best-effort; some kernels reject on unix sockets etc.

    stdin_fd = sys.stdin.fileno()
    stdout_fd = sys.stdout.fileno()
    old_settings = termios.tcgetattr(stdin_fd)
    in_escape = False
    exit_reason = "[Disconnected]"
    try:
        tty.setraw(stdin_fd)
        while True:
            try:
                rlist, _, _ = select.select([sock, sys.stdin], [], [])
            except InterruptedError:
                continue
            if sock in rlist:
                try:
                    data = sock.recv(4096)
                except OSError as e:
                    exit_reason = f"[Connection error: {e}]"
                    break
                if not data:
                    exit_reason = "[Remote closed connection]"
                    break
                os.write(stdout_fd, data)
            if sys.stdin in rlist:
                try:
                    data = os.read(stdin_fd, 1024)
                except OSError:
                    break
                if not data:
                    break
                to_send, in_escape, should_exit = _process_keystrokes(data, in_escape)
                if to_send:
                    try:
                        sock.sendall(to_send)
                    except OSError as e:
                        exit_reason = f"[Send error: {e}]"
                        break
                if should_exit:
                    break
    finally:
        termios.tcsetattr(stdin_fd, termios.TCSADRAIN, old_settings)
        try:
            sock.close()
        except OSError:
            pass
        # Newline so the shell prompt lands on a fresh line after raw mode.
        click.echo("")
        click.echo(exit_reason)


def _connect_direct(port_path: Path, baud: int) -> None:
    """Connect directly to serial port using picocom or minicom."""
    click.echo(f"Connecting to {port_path} at {baud} baud...")
    click.echo("Press Ctrl+A then Ctrl+X to exit (picocom)")
    click.echo("-" * 40)

    # Try picocom first, then minicom
    try:
        subprocess.run(
            ["picocom", "-b", str(baud), str(port_path)],
            check=False,
        )
    except FileNotFoundError:
        try:
            subprocess.run(
                ["minicom", "-b", str(baud), "-D", str(port_path)],
                check=False,
            )
        except FileNotFoundError:
            click.echo("Error: Neither 'picocom' nor 'minicom' found", err=True)
            click.echo("Install with: sudo apt install picocom", err=True)
            sys.exit(1)


def _find_proxy_blocking_sbc(
    manager,
    config: Config,
    *,
    sbc_name: str | None = None,
    port=None,
    port_path: Path | None = None,
) -> tuple[str, dict] | None:
    """Return active proxy state for an SBC targeted by a direct console command."""
    from labctl.serial.proxy import read_proxy_state

    target_sbc = None
    target_port = None
    if sbc_name:
        target_sbc = manager.get_sbc_by_name(sbc_name)
    elif port is not None:
        target_port = port
        target_sbc = manager.get_sbc(port.sbc_id)
    elif port_path is not None:
        try:
            resolved = port_path.resolve(strict=False)
        except OSError:
            resolved = port_path
        for candidate in manager.list_serial_ports():
            if candidate.port_type != PortType.CONSOLE:
                continue
            try:
                candidate_path = Path(candidate.device_path).resolve(strict=False)
            except OSError:
                candidate_path = Path(candidate.device_path)
            if candidate_path == resolved:
                target_port = candidate
                target_sbc = manager.get_sbc(candidate.sbc_id)
                break

    if not target_sbc:
        return None
    if target_port is not None and target_port.port_type != PortType.CONSOLE:
        return None

    state = read_proxy_state(target_sbc.name, config.proxy.log_dir)
    if not state:
        return None
    return target_sbc.name, state


def _refuse_when_proxy_active(
    sbc_name: str, proxy_state: dict, command_name: str
) -> None:
    """Exit with a clear message when a shared proxy already owns the console path."""
    proxy_port = proxy_state.get("proxy_port")
    click.echo(
        f"Error: Shared proxy is active for '{sbc_name}' on port {proxy_port}.",
        err=True,
    )
    click.echo(
        f"Refusing direct '{command_name}' access while the proxy is running.",
        err=True,
    )
    click.echo("Use the shared proxy instead:", err=True)
    click.echo(f"  nc localhost {proxy_port}", err=True)
    click.echo(f"  telnet localhost {proxy_port}", err=True)
    sys.exit(1)


# --- SBC Management Commands ---


@main.command("list")
@click.option("--project", "-p", help="Filter by project name")
@click.option(
    "--status",
    "-s",
    type=click.Choice([s.value for s in Status]),
    help="Filter by status",
)
@click.pass_context
def list_cmd(ctx: click.Context, project: str | None, status: str | None) -> None:
    """List all SBCs."""
    manager = _get_manager(ctx)
    status_filter = Status(status) if status else None

    sbcs = manager.list_sbcs(project=project, status=status_filter)

    if not sbcs:
        click.echo("No SBCs configured. Use 'labctl add <name>' to add one.")
        return

    # Print table
    click.echo(
        f"{'NAME':<15} {'PROJECT':<12} {'STATUS':<10} {'CONSOLE':<20} {'IP':<15}"
    )
    click.echo("-" * 72)

    for sbc in sbcs:
        console = "-"
        if sbc.console_port:
            tcp = sbc.console_port.tcp_port
            console = f"tcp:{tcp}" if tcp else sbc.console_port.device_path

        ip = sbc.primary_ip or "-"
        project_name = sbc.project or "-"

        line = f"{sbc.name:<15} {project_name:<12} {sbc.status.value:<10} "
        line += f"{console:<20} {ip:<15}"
        click.echo(line)


@main.command("add")
@click.argument("name")
@click.option("--project", "-p", help="Project name")
@click.option("--description", "-d", help="Description")
@click.option("--ssh-user", "-u", default="root", help="SSH username (default: root)")
@click.pass_context
def add_cmd(
    ctx: click.Context,
    name: str,
    project: str | None,
    description: str | None,
    ssh_user: str,
) -> None:
    """Add a new SBC."""
    manager = _get_manager(ctx)

    try:
        sbc = manager.create_sbc(
            name=name,
            project=project,
            description=description,
            ssh_user=ssh_user,
        )
        click.echo(f"Added SBC: {sbc.name}")
    except ValueError as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)


@main.command("remove")
@override_claim_option
@click.argument("name")
@click.option("--yes", "-y", is_flag=True, help=_YES_REQUIRED_HELP)
@click.option(
    "--force",
    is_flag=True,
    help="Same as --override-claim (kept for compatibility).",
)
@click.pass_context
def remove_cmd(
    ctx: click.Context, name: str, yes: bool, force: bool, override_claim: bool
) -> None:
    """Remove an SBC.

    Refuses while another user has claimed it, unless --override-claim.
    Your own claim on it (made from the CLI) is released first.
    """
    from labctl.core.models import (
        ClaimConflict,
        ClaimNotFoundError,
        NotClaimantError,
    )

    override = override_claim or force
    manager = _get_manager(ctx)

    sbc = manager.get_sbc_by_name(name)
    if not sbc:
        click.echo(f"Error: SBC '{name}' not found", err=True)
        sys.exit(1)

    _announce_override(_check_claim_cli(ctx, name, override, shared=False, probe=True))
    _confirm_or_require_yes(
        yes,
        f"Remove SBC '{name}' and all associated data?",
        f"removes SBC '{name}'",
    )
    _check_claim_cli(ctx, name, override, shared=False)

    # Any claim left is the user's own (or overridden): release the user's
    # own so the release is recorded, rather than deleted with the board.
    actor = _cli_claim_actor()
    claim = manager.get_active_claim(name)
    if claim is not None and actor.holds(claim):
        try:
            manager.release_claim(
                name, actor.session_id, released_by=_default_agent_name()
            )
        except (ClaimNotFoundError, NotClaimantError):
            pass  # expired, or released meanwhile: delete_sbc decides

    try:
        deleted = manager.delete_sbc(sbc.id, force=override)
    except ClaimConflict as exc:
        _refuse_claimed(name, exc.claim)
    if deleted:
        click.echo(f"Removed SBC: {name}")
    else:
        click.echo(f"Error: Failed to remove SBC '{name}'", err=True)
        sys.exit(1)


@main.command("info")
@click.argument("name")
@click.pass_context
def info_cmd(ctx: click.Context, name: str) -> None:
    """Show detailed information about an SBC."""
    manager = _get_manager(ctx)

    sbc = manager.get_sbc_by_name(name)
    if not sbc:
        click.echo(f"Error: SBC '{name}' not found", err=True)
        sys.exit(1)

    click.echo(f"Name:        {sbc.name}")
    click.echo(f"Project:     {sbc.project or '-'}")
    click.echo(f"Description: {sbc.description or '-'}")
    click.echo(f"SSH User:    {sbc.ssh_user}")
    click.echo(f"Status:      {sbc.status.value}")
    if sbc.custody_ack_required:
        click.echo(
            "Custody:     claims after a 'not functional' release need "
            "--acknowledge-nonfunctional"
        )
    else:
        click.echo("Custody:     no acknowledgement required to claim")
    click.echo()

    # Serial ports
    click.echo("Serial Ports:")
    if sbc.serial_ports:
        for port in sbc.serial_ports:
            tcp = f" (tcp:{port.tcp_port})" if port.tcp_port else ""
            alias = f" [{port.alias}]" if port.alias else ""
            click.echo(
                f"  {port.port_type.value}: {port.device_path}{tcp}"
                f" @ {port.baud_rate}{alias}"
            )
    else:
        click.echo("  (none)")

    # Network addresses
    click.echo("\nNetwork Addresses:")
    if sbc.network_addresses:
        for addr in sbc.network_addresses:
            mac = f" ({addr.mac_address})" if addr.mac_address else ""
            click.echo(f"  {addr.address_type.value}: {addr.ip_address}{mac}")
    else:
        click.echo("  (none)")

    # Power plug
    click.echo("\nPower Plug:")
    if sbc.power_plug:
        plug = sbc.power_plug
        idx = f"[{plug.plug_index}]" if plug.plug_index > 1 else ""
        click.echo(f"  {plug.plug_type.value}: {plug.address}{idx}")
    else:
        click.echo("  (none)")
    if sbc.power_cycle_delay_seconds is not None:
        click.echo(f"  cycle delay: {sbc.power_cycle_delay_seconds}s (per-SBC)")
    else:
        click.echo(f"  cycle delay: {DEFAULT_POWER_CYCLE_DELAY_SECONDS}s (default)")

    # SDWire
    click.echo("\nSDWire:")
    if sbc.sdwire:
        click.echo(
            f"  {sbc.sdwire.name}: {sbc.sdwire.serial_number}"
            f" ({sbc.sdwire.device_type})"
        )
    else:
        click.echo("  (none)")


def _edit_claim_check(ctx, kwargs, override, probe):
    """`edit` only changes the board's own records (shared=False), except
    --cycle-delay: a stored delay is the floor of every board on the plug
    outlet, so setting or clearing it is checked against the boards sharing
    the board's hardware too."""
    return _check_claim_cli(
        ctx,
        kwargs["name"],
        override,
        shared=kwargs.get("cycle_delay") is not None,
        probe=probe,
    )


@main.command("edit")
@claim_checked(check=_edit_claim_check)
@click.argument("name")
@click.option("--rename", "-n", "new_name", help="Rename the SBC")
@click.option("--project", "-p", help="Set project name")
@click.option("--description", "-d", help="Set description")
@click.option("--ssh-user", "-u", help="Set SSH username")
@click.option(
    "--status", "-s", type=click.Choice([s.value for s in Status]), help="Set status"
)
@click.option(
    "--cycle-delay",
    type=float,
    default=None,
    help=(
        "Per-SBC power-cycle off→on delay (seconds, 0-86400). The default "
        "and the minimum for every power cycle of the board: `power cycle`, "
        "the reboot after `sdwire flash`/`update`, `boot-test`, "
        "`enter-recovery`/`exit-recovery`, and MCP/REST/web cycles. Boards "
        "sharing a plug outlet are cycled together, so the largest of their "
        f"minimums applies (a board without one counts as "
        f"{DEFAULT_POWER_CYCLE_DELAY_SECONDS}s). Pass a negative number (e.g. "
        "-1) to clear the override and fall back to the default and minimum "
        f"of {DEFAULT_POWER_CYCLE_DELAY_SECONDS}s."
    ),
)
@click.option(
    "--custody-ack-required/--no-custody-ack-required",
    default=None,
    help=(
        "Require an acknowledgement to claim the board after its last "
        "release said it is not functional ('labctl claim "
        "--acknowledge-nonfunctional', MCP/REST acknowledge_nonfunctional), "
        "or stop requiring it (the default for a new board)."
    ),
)
@click.pass_context
def edit_cmd(
    ctx: click.Context,
    name: str,
    new_name: str | None,
    project: str | None,
    description: str | None,
    ssh_user: str | None,
    status: str | None,
    cycle_delay: float | None,
    custody_ack_required: bool | None,
) -> None:
    """Edit an SBC's properties."""
    manager = _get_manager(ctx)

    sbc = manager.get_sbc_by_name(name)
    if not sbc:
        click.echo(f"Error: SBC '{name}' not found", err=True)
        sys.exit(1)

    # Check if any changes requested
    if all(
        v is None
        for v in [
            new_name,
            project,
            description,
            ssh_user,
            status,
            cycle_delay,
            custody_ack_required,
        ]
    ):
        click.echo(
            "No changes specified. "
            "Use --rename, --project, --description, --ssh-user, --status, "
            "--cycle-delay, or --custody-ack-required/--no-custody-ack-required."
        )
        return

    status_enum = Status(status) if status else None

    try:
        manager.update_sbc(
            sbc.id,
            name=new_name,
            project=project,
            description=description,
            ssh_user=ssh_user,
            status=status_enum,
            power_cycle_delay_seconds=cycle_delay,
            custody_ack_required=custody_ack_required,
        )
    except ValueError as e:
        click.echo(f"Error: {e}. Nothing changed.", err=True)
        sys.exit(1)
    if new_name:
        click.echo(f"Renamed SBC: {name} -> {new_name}")
    else:
        click.echo(f"Updated SBC: {name}")


# --- Port Assignment Commands ---


@main.group("sdwire")
def sdwire_group() -> None:
    """Manage SDWire SD card multiplexers."""
    pass


@sdwire_group.command("discover")
@click.pass_context
def sdwire_discover_cmd(ctx: click.Context) -> None:
    """Discover connected SDWire devices."""
    from labctl.sdwire.controller import discover_sdwire_devices

    manager = _get_manager(ctx)
    known = {d.serial_number: d for d in manager.list_sdwire_devices()}

    try:
        devices = discover_sdwire_devices()
    except RuntimeError as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)

    if not devices:
        click.echo("No SDWire devices found.")
        return

    click.echo(f"{'SERIAL':<25} {'TYPE':<10} {'BLOCK DEV':<12} {'REGISTERED'}")
    click.echo("-" * 60)

    for d in devices:
        reg = known.get(d["serial_number"])
        reg_str = reg.name if reg else "-"
        block = d.get("block_dev") or "-"
        click.echo(
            f"{d['serial_number']:<25} {d['device_type']:<10} " f"{block:<12} {reg_str}"
        )


@sdwire_group.command("add")
@click.argument("name")
@click.argument("serial_number")
@click.option(
    "--type",
    "device_type",
    type=click.Choice(["sdwire", "sdwirec"]),
    default=None,
    help="Device type (auto-detected if not specified)",
)
@click.pass_context
def sdwire_add_cmd(
    ctx: click.Context, name: str, serial_number: str, device_type: str | None
) -> None:
    """Register an SDWire device.

    NAME is a short identifier (e.g., sdwire-1).
    SERIAL_NUMBER is the USB serial (from 'labctl sdwire discover').
    """
    manager = _get_manager(ctx)

    # Auto-detect type from connected devices if not specified
    if device_type is None:
        try:
            from labctl.sdwire.controller import discover_sdwire_devices

            for d in discover_sdwire_devices():
                if d["serial_number"] == serial_number:
                    device_type = d["device_type"]
                    break
        except RuntimeError:
            pass
        if device_type is None:
            device_type = "sdwirec"

    try:
        device = manager.create_sdwire_device(
            name=name,
            serial_number=serial_number,
            device_type=device_type,
        )
        click.echo(
            f"Registered SDWire device: {device.name} ({device.serial_number}) "
            f"type={device.device_type}"
        )
    except Exception as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)


@sdwire_group.command("remove")
@click.argument("name")
@click.option("--yes", "-y", is_flag=True, help=_YES_REQUIRED_HELP)
@click.pass_context
def sdwire_remove_cmd(ctx: click.Context, name: str, yes: bool) -> None:
    """Unregister an SDWire device."""
    manager = _get_manager(ctx)

    device = manager.get_sdwire_device_by_name(name)
    if not device:
        click.echo(f"Error: SDWire device '{name}' not found", err=True)
        sys.exit(1)

    _confirm_or_require_yes(
        yes, f"Remove SDWire device '{name}'?", f"removes SDWire device '{name}'"
    )

    try:
        manager.delete_sdwire_device(device.id)
        click.echo(f"Removed SDWire device: {name}")
    except ValueError as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)


@sdwire_group.command("list")
@click.pass_context
def sdwire_list_cmd(ctx: click.Context) -> None:
    """List all registered SDWire devices."""
    manager = _get_manager(ctx)

    devices = manager.list_sdwire_devices()
    if not devices:
        click.echo(
            "No SDWire devices registered. "
            "Use 'labctl sdwire discover' to find devices."
        )
        return

    # Check assignments
    sbcs = manager.list_sbcs()
    assigned = {}
    for sbc in sbcs:
        if sbc.sdwire:
            assigned[sbc.sdwire.id] = sbc.name

    click.echo(f"{'NAME':<15} {'SERIAL':<25} {'TYPE':<10} {'ASSIGNED TO'}")
    click.echo("-" * 60)

    for d in devices:
        sbc_name = assigned.get(d.id, "-")
        click.echo(f"{d.name:<15} {d.serial_number:<25} {d.device_type:<10} {sbc_name}")


@sdwire_group.command("assign")
@override_claim_option
@click.argument("sbc_name")
@click.argument("device_name")
@click.pass_context
def sdwire_assign_cmd(
    ctx: click.Context, sbc_name: str, device_name: str, override_claim: bool
) -> None:
    """Assign an SDWire device to an SBC."""
    manager = _get_manager(ctx)

    sbc = manager.get_sbc_by_name(sbc_name)
    if not sbc:
        click.echo(f"Error: SBC '{sbc_name}' not found", err=True)
        sys.exit(1)

    device = manager.get_sdwire_device_by_name(device_name)
    if not device:
        click.echo(f"Error: SDWire device '{device_name}' not found", err=True)
        sys.exit(1)

    _check_shared_hardware_cli(
        ctx, sbc_name, override_claim, sdwire_device_id=device.id
    )
    _check_claim_cli(ctx, sbc_name, override_claim, shared=False)

    try:
        manager.assign_sdwire(sbc.id, device.id)
        click.echo(f"Assigned SDWire '{device_name}' to {sbc_name}")
    except ValueError as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)


@sdwire_group.command("unassign")
@destructive_command("Remove the SDWire assignment")
@claim_checked(shared=False)
@click.argument("sbc_name")
@click.pass_context
def sdwire_unassign_cmd(ctx: click.Context, sbc_name: str) -> None:
    """Remove SDWire assignment from an SBC."""
    manager = _get_manager(ctx)

    sbc = manager.get_sbc_by_name(sbc_name)
    if not sbc:
        click.echo(f"Error: SBC '{sbc_name}' not found", err=True)
        sys.exit(1)

    if manager.unassign_sdwire(sbc.id):
        click.echo(f"Removed SDWire assignment from {sbc_name}")
    else:
        click.echo(f"No SDWire assigned to {sbc_name}")


@sdwire_group.command("dut")
@claim_checked()
@click.argument("sbc_name")
@click.pass_context
def sdwire_dut_cmd(ctx: click.Context, sbc_name: str) -> None:
    """Switch SD card to DUT (SBC boots from SD)."""
    from labctl.sdwire.controller import SDWireController

    manager = _get_manager(ctx)

    sbc = manager.get_sbc_by_name(sbc_name)
    if not sbc:
        click.echo(f"Error: SBC '{sbc_name}' not found", err=True)
        sys.exit(1)
    if not sbc.sdwire:
        click.echo(f"Error: No SDWire assigned to '{sbc_name}'", err=True)
        sys.exit(1)

    try:
        ctrl = SDWireController(
            sbc.sdwire.serial_number, sbc.sdwire.device_type, sbc=sbc, db=manager.db
        )
        ctrl.switch_to_dut()
        click.echo(f"SD card switched to DUT: {sbc_name}")
    except RuntimeError as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)


@sdwire_group.command("host")
@destructive_command("Switch the SD card to the host (away from the board)")
@claim_checked()
@click.argument("sbc_name")
@click.option(
    "--force",
    is_flag=True,
    help="Skip the power-off check (risks SD card corruption if the board runs)",
)
@click.pass_context
def sdwire_host_cmd(ctx: click.Context, sbc_name: str, force: bool) -> None:
    """Switch SD card to host (dev machine can flash it).

    Proceeds only when the SBC's plug reports it off, to prevent SD card bus
    contention: refuses when the plug reports it on, when the SBC has no
    plug, or when its state can't be read or is unknown. Use --force to
    override (e.g. the board is halted but its plug is on, or it has no
    plug and you know it is off).
    """
    from labctl.sdwire.controller import SDWireController

    manager = _get_manager(ctx)

    sbc = manager.get_sbc_by_name(sbc_name)
    if not sbc:
        click.echo(f"Error: SBC '{sbc_name}' not found", err=True)
        sys.exit(1)
    if not sbc.sdwire:
        click.echo(f"Error: No SDWire assigned to '{sbc_name}'", err=True)
        sys.exit(1)

    guard_err = _sdwire_host_switch_guard_cli(sbc_name, sbc, force=force)
    if guard_err:
        click.echo(guard_err, err=True)
        sys.exit(1)

    try:
        ctrl = SDWireController(
            sbc.sdwire.serial_number, sbc.sdwire.device_type, sbc=sbc, db=manager.db
        )
        ctrl.switch_to_host()
        # Return only once the card is readable, so a follow-up command or
        # MCP read sees it on the host (same as the MCP sdwire_to_host).
        block_dev = ctrl.wait_for_host()
        msg = f"SD card switched to host: {sbc_name}"
        if block_dev:
            msg += f" ({block_dev})"
        else:
            msg += " (warning: card not readable on the host within 10s)"
        click.echo(msg)
    except RuntimeError as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)


@sdwire_group.command("flash")
@destructive_command("Overwrite the whole SD card")
@claim_checked()
@click.argument("sbc_name")
@click.argument("image", type=click.Path(exists=True, path_type=Path))
@click.option(
    "--no-reboot",
    is_flag=True,
    help="Don't power cycle after flashing (the SBC is left powered off)",
)
@click.option(
    "--copy",
    "-c",
    "post_copies",
    multiple=True,
    help="Copy file to partition 1 after flash (source:dest; repeatable)",
)
@click.option(
    "--no-plug-ok",
    is_flag=True,
    help="The SBC has no power plug and you've made sure it is off: write "
    "the card anyway (refused otherwise). A board with a plug is always "
    "switched off first, and a failed power-off still refuses.",
)
@click.option(
    "--timeout",
    type=click.FloatRange(min=0, min_open=True),
    default=None,
    help="Stop the write after this many seconds (default: 600 plus 1 s per "
    "MiB of image, 8 s per MiB of a .xz/.gz file, and at least 1800).",
)
@click.option(
    "--stall-timeout",
    type=click.FloatRange(min=0, min_open=True),
    default=90,
    show_default=True,
    help="Stop the write when the card has taken no data for this many "
    "seconds (a failing card).",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Show what would happen and change nothing.",
)
@click.pass_context
def sdwire_flash_cmd(
    ctx: click.Context,
    sbc_name: str,
    image: Path,
    no_reboot: bool,
    post_copies: tuple[str, ...],
    no_plug_ok: bool,
    timeout: float | None,
    stall_timeout: float,
    dry_run: bool,
) -> None:
    """Flash an SD card image to an SBC's SDWire.

    Supports .img, .img.xz, and .img.gz formats. Powers the SBC off
    (refusing, writing nothing, if it can't; a board with no plug is
    refused unless --no-plug-ok), switches to host,
    writes the image, optionally copies files to partition 1, switches back
    to DUT, and power-cycles (setting pre_power relays first). With
    --no-reboot the SBC is left powered off.

    The write is stopped after --timeout, or when the card takes no data
    for --stall-timeout seconds; dd is then stopped and the card left on
    the host. If dd can't be confirmed stopped (stuck in a write), it
    says so, keeps your claim renewed, and waits for dd to exit (Ctrl-C
    stops waiting): don't switch or pull the card meanwhile.

    \b
    Examples:
      labctl sdwire flash pi-5 raspios.img
      labctl sdwire flash pi-5 raspios.img.xz -c config.txt:config.txt
      labctl sdwire flash pi-5 raspios.img --no-reboot
      labctl sdwire flash pi-5 raspios.img --stall-timeout 60 --timeout 900
    """
    import time

    from labctl.sdwire.controller import SDWireController

    manager = _get_manager(ctx)

    sbc = manager.get_sbc_by_name(sbc_name)
    if not sbc:
        click.echo(f"Error: SBC '{sbc_name}' not found", err=True)
        sys.exit(1)
    if not sbc.sdwire:
        click.echo(f"Error: No SDWire assigned to '{sbc_name}'", err=True)
        sys.exit(1)

    # Parse and check post-flash copies up front (real run and dry run): a
    # missing source used to fail only after the whole card was overwritten,
    # leaving the board on a half-set-up card.
    post_pairs: list[tuple[str, str]] = []
    for spec in post_copies:
        if ":" not in spec:
            click.echo(f"Warning: Invalid --copy format '{spec}', skipping", err=True)
            continue
        src, dest = spec.split(":", 1)
        if not Path(src).is_file():
            click.echo(f"Error: --copy source not found: {src}", err=True)
            sys.exit(1)
        post_pairs.append((src, dest))

    _require_plug_or_ok(sbc, no_plug_ok)
    reboot_delay = None
    if not no_reboot and sbc.power_plug:
        reboot_delay = _reboot_cycle_delay(manager, sbc)

    if dry_run:
        from labctl.sdwire.controller import _validate_image_file

        try:
            _validate_image_file(str(image))
        except RuntimeError as e:
            click.echo(f"Error: {e}", err=True)
            sys.exit(1)
        steps = [_power_off_step(sbc)]
        steps.append(f"switch SDWire {sbc.sdwire.serial_number} to host")
        steps.append(
            f"overwrite the whole SD card with {image} "
            f"({image.stat().st_size} bytes)"
        )
        steps.extend(
            f"copy {src} -> {dest} on the boot partition" for src, dest in post_pairs
        )
        steps.append("switch the card back to the board")
        if not no_reboot and sbc.power_plug:
            steps.append(
                f"power-cycle {sbc_name} (waiting {reboot_delay.seconds}s between "
                f"off and on: the {reboot_delay.source})"
            )
        click.echo("Dry run: would " + "; ".join(steps) + ". Nothing changed.")
        return

    ctrl = SDWireController(
        sbc.sdwire.serial_number, sbc.sdwire.device_type, sbc=sbc, db=manager.db
    )
    flash_ok = False
    on_dut = False
    keepalive = None

    try:
        # The relays the reboot will need are checked before the board is
        # switched off, not after the card has been written.
        if not no_reboot and sbc.power_plug:
            from labctl.actuators.runtime import ActuationError, check_power_on

            try:
                check_power_on(manager, sbc)
            except ActuationError as e:
                click.echo(f"Error: {e}. Nothing changed.", err=True)
                sys.exit(1)

        # A slow write can outlast the claim: keep the user's claim alive
        # until the writer has exited (#71).
        keepalive = _sdwire_read_keepalive(ctx, manager, sbc_name)

        # The card must not leave a running board (bus contention).
        from labctl.sdwire.power_guard import (
            power_off_before_host_switch,
            refuse_busy_card,
        )

        try:
            refuse_busy_card(ctrl)  # before the board is powered off
        except RuntimeError as e:
            click.echo(f"Error: {e}.", err=True)
            sys.exit(1)
        if sbc.power_plug:
            click.echo("Powering off SBC...")
        try:
            power_off_before_host_switch(manager, sbc, no_plug_ok=no_plug_ok)
        except RuntimeError as e:
            click.echo(f"Error: {e}.", err=True)
            sys.exit(1)

        # Switch to host
        click.echo("Switching SD card to host...")
        ctrl.switch_to_host()
        time.sleep(2)

        block_dev = ctrl.get_block_device(settle_time=2)
        if not block_dev:
            block_dev = ctrl.get_block_device(settle_time=5)
        if not block_dev:
            click.echo("Error: Block device not found (waited 10s)", err=True)
            sys.exit(1)

        # Flash image (includes safety validation)
        click.echo(f"Flashing {image} to {block_dev}...")
        try:
            with _hangup_as_interrupt():
                result = ctrl.flash_image(
                    str(image), timeout=timeout, stall_timeout=stall_timeout
                )
        except KeyboardInterrupt as e:
            # Ctrl-C: the writer was stopped first; say what became of it.
            if getattr(e, "card_write_error", None) is None:
                raise
            raise e.card_write_error from e
        flash_ok = True
        click.echo(
            f"Flash complete: {result['bytes_written']} bytes "
            f"in {result['elapsed_seconds']}s"
        )

        # Post-flash copies
        if post_pairs:
            click.echo("Re-reading partition table...")
            # Bounded without SIGKILL to sudo (#71); its exit status is
            # not checked (a failed re-read shows up in the copies).
            from labctl.sdwire import writer as card_writer

            card_writer.run_root_bounded(
                ["sudo", "-n", "partprobe", block_dev],
                timeout=30,
                what=f"partprobe of {block_dev}",
                busy_keys=(block_dev,),
            )
            time.sleep(2)

            file_pairs = post_pairs  # parsed and checked before flashing

            if file_pairs:
                click.echo("Copying files to boot partition...")
                try:
                    with _hangup_as_interrupt():
                        copied = ctrl.update_files(1, file_pairs)
                except KeyboardInterrupt as e:
                    if getattr(e, "card_write_error", None) is None:
                        raise
                    raise e.card_write_error from e  # umount/sync stopped
                for f in copied["copied"]:
                    click.echo(f"  Copied: {f}")

        # Switch back to DUT
        click.echo("Switching SD card to DUT...")
        ctrl.switch_to_dut()
        on_dut = True

        # Optional power cycle
        if not no_reboot and sbc.power_plug:
            click.echo(f"Power cycling {sbc_name}...")
            from labctl.actuators.runtime import (
                ActuationError,
                power_cycle_with_bindings,
            )
            from labctl.power import PowerController

            power_ctrl = PowerController.from_plug(sbc.power_plug)
            try:
                ok = power_cycle_with_bindings(manager, sbc, power_ctrl, reboot_delay)
            except (ActuationError, RuntimeError) as e:
                raise RuntimeError(
                    f"flashed, but the power cycle failed and {sbc_name} may be "
                    f"off: {e}"
                ) from e
            if not ok:
                raise RuntimeError(f"flashed, but power_on failed on {sbc_name!r}")
            click.echo(f"Power cycled: {sbc_name}")

        click.echo(f"Done! {sbc_name} should boot from the new image.")

    except RuntimeError as e:
        if not getattr(e, "writer_stopped", True):
            click.echo(f"Error: {e}", err=True)
            _wait_for_card_writer(e, keepalive, sbc_name)
            sys.exit(1)
        from labctl.sdwire.writer import CardWriteError

        if not flash_ok or isinstance(e, CardWriteError):
            # A card write cut short (umount or sync stopped): the card may
            # still be mounted on the host; don't hand it to the board.
            click.echo(f"Error: {e}", err=True)
            click.echo("SD card left on host for inspection.", err=True)
        else:
            click.echo(f"Error: {e}", err=True)
            if not on_dut:
                try:
                    ctrl.switch_to_dut()
                except Exception:
                    pass
        sys.exit(1)
    finally:
        if keepalive is not None:
            keepalive.stop()


def _detach_output() -> None:
    """The terminal has hung up: send stdout and stderr to /dev/null, so a
    message (EIO on the closed terminal) can't end a command that still
    has to stop a writer, wait for it and keep the claim renewed (#71)."""
    try:
        devnull = os.open(os.devnull, os.O_WRONLY)
    except OSError:
        return
    for fd in (1, 2):
        try:
            os.dup2(devnull, fd)
        except OSError:
            pass
    os.close(devnull)


@contextmanager
def _hangup_as_interrupt():
    """While a card is written: SIGTERM and SIGHUP (a closed terminal, a
    `kill`) raise KeyboardInterrupt, so the writer is stopped and reaped
    as for Ctrl-C (#71). It runs in its own session, so they wouldn't
    reach it otherwise. Only in the main thread (signal handlers)."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    def interrupt(signum, frame):
        if signum == signal.SIGHUP:
            _detach_output()  # the terminal is gone: messages can't fail
        raise KeyboardInterrupt(signal.Signals(signum).name)

    previous = {
        sig: signal.signal(sig, interrupt) for sig in (signal.SIGTERM, signal.SIGHUP)
    }
    try:
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def _report_card_held(err, keepalive, sbc_name: str) -> bool:
    """A read whose bounded umount was cut short (#71): say so and keep
    the card on the host (its partition may still be mounted, or the
    umount still running: then wait for it with the claim renewed).
    False for a refusal (another write running), where nothing changed."""
    from labctl.sdwire.writer import BUSY

    click.echo(f"Error: {err}", err=True)
    if err.kind == BUSY:
        return False
    if err.writer_stopped:
        click.echo(
            "SD card left on host (its partition may still be mounted there); "
            f"check it, then `labctl sdwire dut {sbc_name}`.",
            err=True,
        )
    else:
        _wait_for_card_writer(err, keepalive, sbc_name, wrote=False)
    return True


def _wait_for_card_writer(err, keepalive, sbc_name: str, wrote: bool = True) -> None:
    """A card write that couldn't be confirmed stopped (#71): keep the
    card on the host and the user's claim renewed (``keepalive``), and
    wait in the foreground until the writer has exited or Ctrl-C."""
    from labctl.sdwire.writer import BUSY

    refused = getattr(err, "kind", None) == BUSY  # another write; ours didn't start
    held = keepalive is not None and keepalive.held
    claim = (
        f"your claim on '{sbc_name}' is renewed until then"
        if held
        else f"no claim of yours keeps '{sbc_name}' reserved"
    )
    # A closed terminal doesn't end the wait (the claim must outlast the
    # writer): output goes to /dev/null and the wait goes on.
    previous_hup = None
    if threading.current_thread() is threading.main_thread():
        previous_hup = signal.signal(
            signal.SIGHUP, lambda signum, frame: _detach_output()
        )
    try:
        where = (
            "Another write is still on the SD card; this command didn't "
            "switch or write it."
            if refused
            else "The SD card stays on the host."
        )
        click.echo(
            f"{where} Waiting for the write to end ({claim}; Ctrl-C stops "
            "waiting)...",
            err=True,
        )
        while not err.wait_for_writer(timeout=60):
            click.echo("  still writing...", err=True)
    except KeyboardInterrupt:
        click.echo(
            "Stopped waiting: the card may still be being written; don't "
            "switch or pull it. Once this command exits, your claim is no "
            "longer renewed.",
            err=True,
        )
        return
    finally:
        if previous_hup is not None:
            signal.signal(signal.SIGHUP, previous_hup)
    if refused:
        click.echo(
            "The other write has ended. Nothing of yours was written: run the "
            "command again.",
            err=True,
        )
        return
    if not wrote:
        click.echo("It has ended; the card can be switched again.", err=True)
        return
    click.echo(
        "The write has ended; the card can be switched again. Its contents "
        "are incomplete: write it again, or check the card.",
        err=True,
    )


@sdwire_group.command("update")
@destructive_command("Change files on the SD card")
@claim_checked()
@click.argument("sbc_name")
@click.option(
    "--partition",
    "-p",
    type=int,
    required=True,
    help="Partition number (e.g., 1 for first partition)",
)
@click.option(
    "--copy",
    "-c",
    "copies",
    multiple=True,
    help="File to copy as source:dest (dest relative to partition root)",
)
@click.option(
    "--rename",
    "-r",
    "renames",
    multiple=True,
    help="Rename file as oldname:newname (both relative to partition root)",
)
@click.option(
    "--delete",
    "-d",
    "deletes",
    multiple=True,
    help="Delete file (relative to partition root)",
)
@click.option(
    "--reboot",
    is_flag=True,
    help="Power cycle the SBC after updating (otherwise it is left off)",
)
@click.option(
    "--no-plug-ok",
    is_flag=True,
    help="The SBC has no power plug and you've made sure it is off: write "
    "the card anyway (refused otherwise). A board with a plug is always "
    "switched off first, and a failed power-off still refuses.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Show what would happen and change nothing.",
)
@click.pass_context
def sdwire_update_cmd(
    ctx: click.Context,
    sbc_name: str,
    partition: int,
    copies: tuple[str, ...],
    renames: tuple[str, ...],
    deletes: tuple[str, ...],
    reboot: bool,
    no_plug_ok: bool,
    dry_run: bool,
) -> None:
    """Copy, rename, and/or delete files on a partition on an SBC's SD card.

    Powers the SBC off (refusing, writing nothing, if it can't; a board
    with no plug is refused unless --no-plug-ok), switches to host, mounts the
    partition, performs operations (copies first, then renames, then
    deletes), unmounts, and switches back to DUT. With --reboot it then
    power-cycles (setting pre_power relays first); without it the SBC is
    left powered off.

    \b
    Examples:
      labctl sdwire update pi-5 -p 1 --copy kernel.img:kernel_2712.img
      labctl sdwire update pi-5 -p 1 --rename armstub.bin:armstub.bin.disabled
      labctl sdwire update pi-5 -p 1 --delete old-config.txt
      labctl sdwire update pi-5 -p 1 -c fw.bin:firmware.bin -r old.bin:old.bin.bak -d stale.txt --reboot
    """  # noqa: E501
    from labctl.sdwire.controller import SDWireController

    if not copies and not renames and not deletes:
        click.echo(
            "Error: At least one --copy, --rename, or --delete is required",
            err=True,
        )
        sys.exit(1)

    manager = _get_manager(ctx)

    sbc = manager.get_sbc_by_name(sbc_name)
    if not sbc:
        click.echo(f"Error: SBC '{sbc_name}' not found", err=True)
        sys.exit(1)
    if not sbc.sdwire:
        click.echo(f"Error: No SDWire assigned to '{sbc_name}'", err=True)
        sys.exit(1)

    # Parse copy pairs
    file_pairs = []
    for copy_spec in copies:
        if ":" not in copy_spec:
            click.echo(
                f"Error: Invalid --copy format '{copy_spec}'. Use source:dest",
                err=True,
            )
            sys.exit(1)
        src, dest = copy_spec.split(":", 1)
        if not Path(src).exists():
            click.echo(f"Error: Source file not found: {src}", err=True)
            sys.exit(1)
        file_pairs.append((src, dest))

    # Parse rename pairs
    rename_pairs = []
    for rename_spec in renames:
        if ":" not in rename_spec:
            click.echo(
                f"Error: Invalid --rename format '{rename_spec}'. Use oldname:newname",
                err=True,
            )
            sys.exit(1)
        old_name, new_name = rename_spec.split(":", 1)
        rename_pairs.append((old_name, new_name))

    # Deletes are just filenames, no parsing needed
    delete_list = list(deletes)

    _require_plug_or_ok(sbc, no_plug_ok)
    reboot_delay = None
    if reboot and sbc.power_plug:
        reboot_delay = _reboot_cycle_delay(manager, sbc)

    if dry_run:
        steps = [_power_off_step(sbc)]
        steps.append(
            f"switch SDWire {sbc.sdwire.serial_number} to host and mount "
            f"partition {partition}"
        )
        steps.extend(f"copy {src} -> {dest}" for src, dest in file_pairs)
        steps.extend(f"rename {old} -> {new}" for old, new in rename_pairs)
        steps.extend(f"delete {name}" for name in delete_list)
        steps.append("unmount and switch the card back to the board")
        if reboot and sbc.power_plug:
            steps.append(
                f"power-cycle {sbc_name} (waiting {reboot_delay.seconds}s between "
                f"off and on: the {reboot_delay.source})"
            )
        click.echo("Dry run: would " + "; ".join(steps) + ". Nothing changed.")
        return

    ctrl = SDWireController(
        sbc.sdwire.serial_number, sbc.sdwire.device_type, sbc=sbc, db=manager.db
    )
    keepalive = None

    try:
        # The relays the reboot will need are checked before the board is
        # switched off, not after the card has been written.
        if reboot and sbc.power_plug:
            from labctl.actuators.runtime import ActuationError, check_power_on

            try:
                check_power_on(manager, sbc)
            except ActuationError as e:
                click.echo(f"Error: {e}. Nothing changed.", err=True)
                sys.exit(1)

        # Step 0: power off; the card must not leave a running board (bus
        # contention), so nothing is flashed if that fails.
        from labctl.sdwire.power_guard import (
            power_off_before_host_switch,
            refuse_busy_card,
        )

        try:
            refuse_busy_card(ctrl)  # before the board is powered off
        except RuntimeError as e:
            click.echo(f"Error: {e}.", err=True)
            sys.exit(1)
        if sbc.power_plug:
            click.echo(f"Powering off {sbc_name}...")
        try:
            power_off_before_host_switch(manager, sbc, no_plug_ok=no_plug_ok)
        except RuntimeError as e:
            click.echo(f"Error: {e}.", err=True)
            sys.exit(1)

        # Keep the user's claim alive while the card is written, and until
        # a flush that couldn't be confirmed stopped has ended (#71).
        keepalive = _sdwire_read_keepalive(ctx, manager, sbc_name)

        # Step 1: Switch to host
        click.echo("Switching SD card to host...")
        ctrl.switch_to_host()

        import time

        time.sleep(2)  # Wait for block device and partitions to appear

        # Step 2: Mount and perform operations
        click.echo(f"Mounting partition {partition}...")
        try:
            with _hangup_as_interrupt():
                result = ctrl.update_files(
                    partition,
                    file_pairs,
                    renames=rename_pairs or None,
                    deletes=delete_list or None,
                )
        except KeyboardInterrupt as e:
            if getattr(e, "card_write_error", None) is None:
                raise
            raise e.card_write_error from e  # umount/sync stopped
        for f in result["copied"]:
            click.echo(f"  Copied: {f}")
        for f in result["renamed"]:
            click.echo(f"  Renamed: {f}")
        for f in result["deleted"]:
            click.echo(f"  Deleted: {f}")

        # Step 3: Switch back to DUT
        click.echo("Switching SD card to DUT...")
        ctrl.switch_to_dut()

        # Step 4: Optional power cycle
        if reboot and sbc.power_plug:
            click.echo(f"Power cycling {sbc_name}...")
            from labctl.actuators.runtime import (
                ActuationError,
                power_cycle_with_bindings,
            )
            from labctl.power import PowerController

            power_ctrl = PowerController.from_plug(sbc.power_plug)
            try:
                ok = power_cycle_with_bindings(manager, sbc, power_ctrl, reboot_delay)
            except (ActuationError, RuntimeError) as e:
                raise RuntimeError(
                    f"files updated, but the power cycle failed and {sbc_name} "
                    f"may be off: {e}"
                ) from e
            if not ok:
                raise RuntimeError(
                    f"files updated, but power_on failed on {sbc_name!r}"
                )
            click.echo(f"Power cycled: {sbc_name}")
        elif reboot and not sbc.power_plug:
            click.echo("Warning: --reboot requested but no power plug assigned")

        click.echo("Done!")

    except RuntimeError as e:
        click.echo(f"Error: {e}", err=True)
        if not getattr(e, "writer_stopped", True):
            _wait_for_card_writer(e, keepalive, sbc_name)
        sys.exit(1)
    finally:
        if keepalive is not None:
            keepalive.stop()


@sdwire_group.command("ls")
@claim_checked()
@click.argument("sbc_name")
@click.option(
    "--partition",
    "-p",
    type=int,
    required=True,
    help="Partition number (e.g., 1 for first partition)",
)
@click.option(
    "--path",
    "target_path",
    default="/",
    show_default=True,
    help="Absolute path within the partition",
)
@click.option("--recursive", "-r", is_flag=True, help="Recurse into subdirectories")
@click.option(
    "--max-entries",
    type=int,
    default=1000,
    show_default=True,
    help="Safety cap on returned entries",
)
@click.option(
    "--force",
    is_flag=True,
    help="Skip the power-off check when the card must be switched from the "
    "board (risks SD card corruption if it runs)",
)
@click.pass_context
def sdwire_ls_cmd(
    ctx: click.Context,
    sbc_name: str,
    partition: int,
    target_path: str,
    recursive: bool,
    max_entries: int,
    force: bool,
) -> None:
    """List directory contents on an SBC SD card partition.

    Switches the card to the host, reads it, and switches it back to the
    SBC, only when the SBC's plug reports it off (no plug or an unreadable
    plug refuses too; --force skips the check). A card already on the host
    is read in place and left there. Prints JSON.
    """
    from labctl.sdwire.controller import SDWireController

    manager = _get_manager(ctx)
    sbc = manager.get_sbc_by_name(sbc_name)
    if not sbc:
        click.echo(f"Error: SBC '{sbc_name}' not found", err=True)
        sys.exit(1)
    if not sbc.sdwire:
        click.echo(f"Error: No SDWire assigned to '{sbc_name}'", err=True)
        sys.exit(1)
    # A read: not recorded (its host round trip restores the card).
    ctrl = SDWireController(sbc.sdwire.serial_number, sbc.sdwire.device_type)
    needs_switch = _sdwire_read_needs_switch(sbc_name, sbc, ctrl, force)
    host_switched = False
    card_held = False  # a cut-short umount: never switch the card back
    from labctl.sdwire.writer import CardWriteError

    cleanup_error: RuntimeError | None = None
    output: str
    # Renews the user's claim while the card is held (also while waiting
    # for an umount that couldn't be confirmed stopped, #71).
    keepalive = _sdwire_read_keepalive(ctx, manager, sbc_name)

    try:
        if needs_switch:
            ctrl.switch_to_host()
            host_switched = True
            time.sleep(2)
        result = ctrl.list_files(
            partition=partition,
            path=target_path,
            recursive=recursive,
            max_entries=max_entries,
        )
        output = json.dumps(
            {
                "sbc_name": sbc_name,
                "partition": partition,
                "path": target_path,
                **result,
            },
            indent=2,
        )
    except FileNotFoundError:
        click.echo(f"Error: Path not found: {target_path}", err=True)
        sys.exit(1)
    except PermissionError:
        click.echo(f"Error: Permission denied: {target_path}", err=True)
        sys.exit(1)
    except NotADirectoryError:
        click.echo(f"Error: Not a directory: {target_path}", err=True)
        sys.exit(1)
    except CardWriteError as e:  # a bounded umount cut short (#71)
        card_held = _report_card_held(e, keepalive, sbc_name)
        sys.exit(1)
    except KeyboardInterrupt as e:  # Ctrl-C during the bounded umount
        if getattr(e, "card_write_error", None) is None:
            raise
        card_held = _report_card_held(e.card_write_error, keepalive, sbc_name)
        sys.exit(1)
    except RuntimeError as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)
    finally:
        try:
            if host_switched and not card_held:
                try:
                    ctrl.switch_to_dut()
                except RuntimeError as e:
                    cleanup_error = e
        finally:
            keepalive.stop()

    if cleanup_error:
        click.echo(
            f"Error: Failed to restore SD card to DUT mode: {cleanup_error}",
            err=True,
        )
        sys.exit(1)
    click.echo(output)


@sdwire_group.command("cat")
@claim_checked()
@click.argument("sbc_name")
@click.option(
    "--partition",
    "-p",
    type=int,
    required=True,
    help="Partition number (e.g., 1 for first partition)",
)
@click.option("--path", "target_path", required=True, help="Absolute file path")
@click.option(
    "--max-bytes",
    type=int,
    default=1024 * 1024,
    show_default=True,
    help="Refuse to print more than this many bytes",
)
@click.option(
    "--encoding",
    type=click.Choice(["text", "base64", "hex"]),
    default="text",
    show_default=True,
    help="Output encoding",
)
@click.option(
    "--offset",
    type=int,
    default=0,
    show_default=True,
    help="Byte to start reading at",
)
@click.option(
    "--length",
    type=int,
    default=None,
    help="Bytes to read from --offset (default: to the end; at most " "--max-bytes)",
)
@click.option(
    "--force",
    is_flag=True,
    help="Skip the power-off check when the card must be switched from the "
    "board (risks SD card corruption if it runs)",
)
@click.pass_context
def sdwire_cat_cmd(
    ctx: click.Context,
    sbc_name: str,
    partition: int,
    target_path: str,
    max_bytes: int,
    encoding: str,
    offset: int,
    length: int | None,
    force: bool,
) -> None:
    """Read a file, or part of one, from an SBC SD card partition.

    Switches the card to the host, reads it, and switches it back to the
    SBC, only when the SBC's plug reports it off (no plug or an unreadable
    plug refuses too; --force skips the check). A card already on the host
    is read in place and left there. Prints JSON; "truncated" is true when
    the file goes on past what was printed.
    """
    from labctl.sdwire.controller import (
        SDWireArgumentError,
        SDWireController,
        SDWireSymlinkError,
        validate_read_args,
    )

    # Arguments are checked before the card is touched.
    try:
        validate_read_args(max_bytes, encoding, offset, length)
    except SDWireArgumentError as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)
    manager = _get_manager(ctx)
    sbc = manager.get_sbc_by_name(sbc_name)
    if not sbc:
        click.echo(f"Error: SBC '{sbc_name}' not found", err=True)
        sys.exit(1)
    if not sbc.sdwire:
        click.echo(f"Error: No SDWire assigned to '{sbc_name}'", err=True)
        sys.exit(1)
    # A read: not recorded (its host round trip restores the card).
    ctrl = SDWireController(sbc.sdwire.serial_number, sbc.sdwire.device_type)
    needs_switch = _sdwire_read_needs_switch(sbc_name, sbc, ctrl, force)
    host_switched = False
    card_held = False  # a cut-short umount: never switch the card back
    from labctl.sdwire.writer import CardWriteError

    cleanup_error: Exception | None = None
    output: str
    # A large file can take long enough to outlast the user's claim: keep
    # it alive until the card is back (#79 review 6).
    keepalive = _sdwire_read_keepalive(ctx, manager, sbc_name)

    try:
        if needs_switch:
            ctrl.switch_to_host()
            host_switched = True
            _sdwire_cli_wait_for_host(ctrl)
        result = ctrl.read_file(
            partition=partition,
            path=target_path,
            max_bytes=max_bytes,
            encoding=encoding,
            offset=offset,
            length=length,
        )
        output = json.dumps(
            {
                "sbc_name": sbc_name,
                "partition": partition,
                "path": target_path,
                **result,
            },
            indent=2,
        )
    except FileNotFoundError:
        click.echo(f"Error: Path not found: {target_path}", err=True)
        sys.exit(1)
    except PermissionError:
        click.echo(f"Error: Permission denied: {target_path}", err=True)
        sys.exit(1)
    except IsADirectoryError:
        click.echo(f"Error: Not a file: {target_path}", err=True)
        sys.exit(1)
    except SDWireArgumentError as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)
    except ValueError as e:
        if str(e) == "binary_content":
            click.echo(
                (
                    f"Error: File is not valid UTF-8: {target_path}. "
                    "Retry with --encoding base64."
                    if offset == 0 and length is None
                    else f"Error: Range is not valid UTF-8: {target_path}. "
                    "The file may be text: a range that starts or ends inside "
                    "a UTF-8 character fails this way. Read it in parts with "
                    "--encoding base64."
                ),
                err=True,
            )
        else:
            click.echo(f"Error: {e}", err=True)
        sys.exit(1)
    except SDWireSymlinkError as e:
        click.echo(
            f"Error: Refusing to follow symlink: {target_path} -> {e.target}",
            err=True,
        )
        sys.exit(1)
    except CardWriteError as e:  # a bounded umount cut short (#71)
        card_held = _report_card_held(e, keepalive, sbc_name)
        sys.exit(1)
    except KeyboardInterrupt as e:  # Ctrl-C during the bounded umount
        if getattr(e, "card_write_error", None) is None:
            raise
        card_held = _report_card_held(e.card_write_error, keepalive, sbc_name)
        sys.exit(1)
    except RuntimeError as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)
    except OSError as e:  # e.g. EIO from the card reader
        click.echo(f"Error: Read failed: {target_path}: {e}", err=True)
        sys.exit(1)
    finally:
        try:
            if host_switched and not card_held:
                try:
                    ctrl.switch_to_dut()
                except (RuntimeError, OSError) as e:  # OSError: a USBError
                    cleanup_error = e
        finally:
            keepalive.stop()

    if cleanup_error:
        click.echo(
            f"Error: Failed to restore SD card to DUT mode: {cleanup_error}",
            err=True,
        )
        sys.exit(1)
    click.echo(output)


def _sdwire_cli_wait_for_host(ctrl) -> None:
    """Wait for a card just switched to the host. When it doesn't show up
    in time, warn and read anyway: without the sudo dd rule the probe can
    miss a card that reads fine, and a failure that follows then points
    at the switch (#79 review 8)."""
    if ctrl.wait_for_host() is None:
        click.echo(
            "Warning: SD card not readable on the host within 10 s of "
            "switching; trying anyway",
            err=True,
        )


def _sdwire_read_keepalive(ctx: click.Context, manager, sbc_name: str, **options):
    """A started ClaimKeepalive for the user's claim on ``sbc_name``, for
    an SD card read (sdwire cat/hash) that holds the card on the host, or
    a flash (kept until the writer has exited, #71)."""
    from labctl.core.claim_keepalive import ClaimKeepalive

    return ClaimKeepalive(
        manager,
        sbc_name,
        _cli_claim_actor(),
        enabled=ctx.obj["config"].claims.enabled,
        allowed_claim_ids=ctx.obj.get("overridden_claims", ()),
        **options,
    ).start()


@sdwire_group.command("hash")
@claim_checked()
@click.argument("sbc_name")
@click.option(
    "--partition",
    "-p",
    type=int,
    required=True,
    help="Partition number (e.g., 1 for first partition)",
)
@click.option("--path", "target_path", required=True, help="Absolute file path")
@click.option(
    "--algorithm",
    "-a",
    type=click.Choice(list(HASH_ALGORITHMS)),
    default="sha256",
    show_default=True,
    help="Hash algorithm",
)
@click.option(
    "--offset",
    type=int,
    default=0,
    show_default=True,
    help="Byte to start hashing at",
)
@click.option(
    "--length",
    type=int,
    default=None,
    help="Bytes to hash from --offset (default: to the end)",
)
@click.option(
    "--force",
    is_flag=True,
    help="Skip the power-off check when the card must be switched from the "
    "board (risks SD card corruption if it runs)",
)
@click.pass_context
def sdwire_hash_cmd(
    ctx: click.Context,
    sbc_name: str,
    partition: int,
    target_path: str,
    algorithm: str,
    offset: int,
    length: int | None,
    force: bool,
) -> None:
    """Hash a file, or a byte range of one, on an SBC SD card partition.

    Hashed on this host in chunks, so any size of file works. Card
    handling as `sdwire cat`. Prints JSON with "digest" (lowercase hex),
    "bytes_hashed" and "changed" (true when the file changed while it was
    hashed: hash it again).
    """
    from labctl.sdwire.controller import (
        SDWireArgumentError,
        SDWireController,
        SDWireSymlinkError,
        validate_hash_args,
    )

    try:
        validate_hash_args(algorithm, offset, length)
    except SDWireArgumentError as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)
    manager = _get_manager(ctx)
    sbc = manager.get_sbc_by_name(sbc_name)
    if not sbc:
        click.echo(f"Error: SBC '{sbc_name}' not found", err=True)
        sys.exit(1)
    if not sbc.sdwire:
        click.echo(f"Error: No SDWire assigned to '{sbc_name}'", err=True)
        sys.exit(1)
    # A read: not recorded (its host round trip restores the card).
    ctrl = SDWireController(sbc.sdwire.serial_number, sbc.sdwire.device_type)
    needs_switch = _sdwire_read_needs_switch(sbc_name, sbc, ctrl, force)
    host_switched = False
    card_held = False  # a cut-short umount: never switch the card back
    from labctl.sdwire.writer import CardWriteError

    cleanup_error: Exception | None = None
    output: str
    # A large file can take long enough to outlast the user's claim: keep
    # it alive until the card is back (#79 review 6).
    keepalive = _sdwire_read_keepalive(ctx, manager, sbc_name)

    try:
        if needs_switch:
            ctrl.switch_to_host()
            host_switched = True
            _sdwire_cli_wait_for_host(ctrl)
        result = ctrl.hash_file(
            partition=partition,
            path=target_path,
            algorithm=algorithm,
            offset=offset,
            length=length,
        )
        output = json.dumps(
            {
                "sbc_name": sbc_name,
                "partition": partition,
                "path": target_path,
                **result,
            },
            indent=2,
        )
    except FileNotFoundError:
        click.echo(f"Error: Path not found: {target_path}", err=True)
        sys.exit(1)
    except PermissionError:
        click.echo(f"Error: Permission denied: {target_path}", err=True)
        sys.exit(1)
    except IsADirectoryError:
        click.echo(f"Error: Not a file: {target_path}", err=True)
        sys.exit(1)
    except SDWireArgumentError as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)
    except SDWireSymlinkError as e:
        click.echo(
            f"Error: Refusing to follow symlink: {target_path} -> {e.target}",
            err=True,
        )
        sys.exit(1)
    except CardWriteError as e:  # a bounded umount cut short (#71)
        card_held = _report_card_held(e, keepalive, sbc_name)
        sys.exit(1)
    except KeyboardInterrupt as e:  # Ctrl-C during the bounded umount
        if getattr(e, "card_write_error", None) is None:
            raise
        card_held = _report_card_held(e.card_write_error, keepalive, sbc_name)
        sys.exit(1)
    except RuntimeError as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)
    except OSError as e:  # e.g. EIO from the card reader
        click.echo(f"Error: Read failed: {target_path}: {e}", err=True)
        sys.exit(1)
    finally:
        try:
            if host_switched and not card_held:
                try:
                    ctrl.switch_to_dut()
                except (RuntimeError, OSError) as e:  # OSError: a USBError
                    cleanup_error = e
        finally:
            keepalive.stop()

    if cleanup_error:
        click.echo(
            f"Error: Failed to restore SD card to DUT mode: {cleanup_error}",
            err=True,
        )
        sys.exit(1)
    click.echo(output)


@sdwire_group.command("info")
@claim_checked()
@click.argument("sbc_name")
@click.option(
    "--force",
    is_flag=True,
    help="Skip the power-off check when the card must be switched from the "
    "board (risks SD card corruption if it runs)",
)
@click.pass_context
def sdwire_info_cmd(ctx: click.Context, sbc_name: str, force: bool) -> None:
    """Show partition metadata for an SBC SD card.

    Switches the card to the host, reads the partition table (sudo parted,
    blkid), and switches it back, only when the SBC's plug reports it off
    (no plug or an unreadable plug refuses too; --force skips the check). A
    card already on the host is read in place and left there. Prints JSON.
    """
    from labctl.sdwire.controller import SDWireController

    manager = _get_manager(ctx)
    sbc = manager.get_sbc_by_name(sbc_name)
    if not sbc:
        click.echo(f"Error: SBC '{sbc_name}' not found", err=True)
        sys.exit(1)
    if not sbc.sdwire:
        click.echo(f"Error: No SDWire assigned to '{sbc_name}'", err=True)
        sys.exit(1)
    # A read: not recorded (its host round trip restores the card).
    ctrl = SDWireController(sbc.sdwire.serial_number, sbc.sdwire.device_type)
    needs_switch = _sdwire_read_needs_switch(sbc_name, sbc, ctrl, force)
    host_switched = False
    cleanup_error: RuntimeError | None = None
    output: str

    try:
        if needs_switch:
            ctrl.switch_to_host()
            host_switched = True
            time.sleep(2)
        result = ctrl.get_disk_info()
        output = json.dumps({"sbc_name": sbc_name, **result}, indent=2)
    except RuntimeError as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)
    finally:
        if host_switched:
            try:
                ctrl.switch_to_dut()
            except RuntimeError as e:
                cleanup_error = e

    if cleanup_error:
        click.echo(
            f"Error: Failed to restore SD card to DUT mode: {cleanup_error}",
            err=True,
        )
        sys.exit(1)
    click.echo(output)


@main.group("serial")
def serial_group() -> None:
    """Manage USB-serial adapters."""
    pass


@serial_group.command("discover")
@click.option("--json-output", "-j", "json_out", is_flag=True, help="Output as JSON")
@click.pass_context
def serial_discover_cmd(ctx: click.Context, json_out: bool) -> None:
    """Discover connected USB-serial devices."""
    import json

    from labctl.serial.udev import discover_usb_serial

    manager = _get_manager(ctx)
    devices = discover_usb_serial()
    known = {d.usb_path: d for d in manager.list_serial_devices()}

    if json_out:
        click.echo(json.dumps(devices, indent=2))
        return

    if not devices:
        click.echo("No USB-serial devices found.")
        return

    click.echo(
        f"{'DEVICE':<12} {'USB PATH':<15} {'VENDOR':<20} {'MODEL':<25} {'REGISTERED'}"
    )
    click.echo("-" * 85)

    for d in devices:
        reg = known.get(d["usb_path"])
        reg_str = reg.name if reg else "-"
        click.echo(
            f"{d['device']:<12} {d['usb_path']:<15} "
            f"{d['vendor'][:18]:<20} {d['model'][:23]:<25} {reg_str}"
        )


@serial_group.command("add")
@click.argument("name")
@click.argument("usb_path")
@click.option("--vendor", help="Vendor name")
@click.option("--model", help="Model name")
@click.option("--serial-number", help="USB serial number")
@click.pass_context
def serial_add_cmd(
    ctx: click.Context,
    name: str,
    usb_path: str,
    vendor: str | None,
    model: str | None,
    serial_number: str | None,
) -> None:
    """Register a USB-serial adapter.

    NAME is a short identifier (e.g., port-1, cp2102-a).
    USB_PATH is the physical USB path (e.g., 1-10.1.3).
    """
    manager = _get_manager(ctx)

    try:
        device = manager.create_serial_device(
            name=name,
            usb_path=usb_path,
            vendor=vendor,
            model=model,
            serial_number=serial_number,
        )
        click.echo(f"Registered serial device: {device.name} ({device.usb_path})")
        click.echo(f"Udev symlink: /dev/lab/{device.name}")
        click.echo("Run 'labctl serial udev --install' to activate udev rules.")
    except Exception as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)


def _serial_remove_claim_check(ctx, kwargs, override, probe):
    """An adapter belongs to every board with a port on it, by any path
    (``/dev/lab/<name>``, its registration, or a path resolving to the
    same device node, such as the ``/dev/ttyUSB0`` behind the link)."""
    if not ctx.obj["config"].claims.enabled:
        return []
    manager = _get_manager(ctx)
    device = manager.get_serial_device_by_name(kwargs["name"])
    if not device:
        return []  # the command reports it
    boards = manager.sbcs_sharing_hardware(
        serial_device_path=f"/dev/lab/{device.name}", serial_device_id=device.id
    )
    return _check_claims_of_cli(ctx, boards, override, probe=probe)


@serial_group.command("remove")
@destructive_command("Unregister a USB-serial adapter", strict=True)
@claim_checked(check=_serial_remove_claim_check)
@click.argument("name")
@click.pass_context
def serial_remove_cmd(ctx: click.Context, name: str) -> None:
    """Unregister a USB-serial adapter.

    Refuses when a board someone else has claimed has a port on the
    adapter, by any path that reaches it (--override-claim to proceed).
    """
    manager = _get_manager(ctx)

    device = manager.get_serial_device_by_name(name)
    if not device:
        click.echo(f"Error: Serial device '{name}' not found", err=True)
        sys.exit(1)

    try:
        manager.delete_serial_device(device.id)
        click.echo(f"Removed serial device: {name}")
        click.echo("Run 'labctl serial udev --install' to update udev rules.")
    except ValueError as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)


@serial_group.command("list")
@click.pass_context
def serial_list_cmd(ctx: click.Context) -> None:
    """List all registered USB-serial adapters."""
    manager = _get_manager(ctx)

    devices = manager.list_serial_devices()
    if not devices:
        click.echo(
            "No serial devices registered. "
            "Use 'labctl serial discover' to find devices."
        )
        return

    # Check which devices are in use
    ports = manager.list_serial_ports()
    in_use = {}
    sbc_names = {s.id: s.name for s in manager.list_sbcs()}
    for p in ports:
        if p.serial_device_id:
            sbc_name = sbc_names.get(p.sbc_id, "?")
            alias = p.alias or ""
            in_use[p.serial_device_id] = f"{sbc_name} ({alias})" if alias else sbc_name

    click.echo(
        f"{'NAME':<15} {'USB PATH':<15} {'VENDOR':<18} {'MODEL':<20} {'ASSIGNED TO'}"
    )
    click.echo("-" * 80)

    for d in devices:
        assigned = in_use.get(d.id, "-")
        vendor = (d.vendor or "-")[:16]
        model = (d.model or "-")[:18]
        click.echo(f"{d.name:<15} {d.usb_path:<15} {vendor:<18} {model:<20} {assigned}")


@serial_group.command("repair")
@click.option(
    "--apply",
    is_flag=True,
    help="Write the repair. Without this flag, prints the plan only.",
)
@click.pass_context
def serial_repair_cmd(ctx: click.Context, apply: bool) -> None:
    """Backfill missing serial_device_id links on serial_ports rows.

    When a port is assigned by device-path alone (CLI without
    `--serial-device`, or by an older MCP tool), the FK to
    `serial_devices` may be left NULL. The port still works, but
    `labctl serial list` shows the adapter as unassigned.

    This command scans for NULL-FK rows and repairs them by matching
    `device_path` against registered adapter names. Dry-run by default.
    """
    manager = _get_manager(ctx)
    results = manager.repair_serial_port_links(apply=apply)

    if not results:
        click.echo("No orphan serial-port links found.")
        return

    click.echo(
        f"{'PORT':<6} {'SBC_ID':<7} {'ALIAS':<26} {'DEVICE_PATH':<24} "
        f"{'RESOLVED':<14} STATUS"
    )
    click.echo("-" * 95)
    for e in results:
        resolved = e["resolved_name"] or "-"
        click.echo(
            f"{e['port_id']:<6} {e['sbc_id']:<7} "
            f"{(e['alias'] or '-'):<26} {(e['device_path'] or '-'):<24} "
            f"{resolved:<14} {e['status']}"
        )

    applied = sum(1 for e in results if e["status"] == "applied")
    repaired = sum(1 for e in results if e["status"] == "repaired")
    unresolved = sum(1 for e in results if e["status"] == "unresolvable")

    click.echo()
    if apply:
        click.echo(f"Applied: {applied}.  Unresolvable: {unresolved}.")
    else:
        click.echo(
            f"Would repair: {repaired}.  Unresolvable: {unresolved}.  "
            f"Re-run with --apply to write."
        )


@serial_group.command("rename")
@click.argument("name")
@click.argument("new_name")
@click.pass_context
def serial_rename_cmd(ctx: click.Context, name: str, new_name: str) -> None:
    """Rename a USB-serial adapter."""
    manager = _get_manager(ctx)

    device = manager.get_serial_device_by_name(name)
    if not device:
        click.echo(f"Error: Serial device '{name}' not found", err=True)
        sys.exit(1)

    try:
        manager.rename_serial_device(device.id, new_name)
        click.echo(f"Renamed: {name} -> {new_name}")
        click.echo("Run 'labctl serial udev --install' to update udev rules.")
    except Exception as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)


def _serial_udev_claim_check(ctx, kwargs, override, probe):
    """Installing the rules removes or re-points the ``/dev/lab/<name>``
    links that differ from the installed file; refuse when a board someone
    else has claimed reaches its adapter through one of them. A rules file
    that can't be read counts as changing every link."""
    if not kwargs.get("install") or not ctx.obj["config"].claims.enabled:
        return []
    from labctl.serial.udev import changed_links, installed_rule_links

    manager = _get_manager(ctx)
    devices = manager.list_serial_devices()
    if not devices:
        return []  # nothing is installed
    old = installed_rule_links()
    if old is None:
        boards = manager.sbcs_using_serial_links(None)
    else:
        new = {d.name: d.usb_path for d in devices}
        boards = manager.sbcs_using_serial_links(changed_links(old, new))
    return _check_claims_of_cli(ctx, boards, override, probe=probe)


@serial_group.command("udev")
@claim_checked(check=_serial_udev_claim_check)
@click.option("--install", is_flag=True, help="Install rules to /etc/udev/rules.d/")
@click.option("--reload", is_flag=True, help="Reload udev rules after install")
@click.pass_context
def serial_udev_cmd(ctx: click.Context, install: bool, reload: bool) -> None:
    """Generate udev rules from registered serial devices.

    With --install, refuses when the new rules would remove or re-point a
    /dev/lab/<name> link that a board someone else has claimed uses for a
    port (--override-claim to proceed).
    """
    from labctl.serial.udev import (
        device_group_note,
        generate_udev_rules,
        install_udev_rules,
        reload_udev,
    )

    manager = _get_manager(ctx)
    devices = manager.list_serial_devices()

    if not devices:
        click.echo("No serial devices registered. Nothing to generate.")
        return

    rules = generate_udev_rules(devices)

    if install:
        try:
            install_udev_rules(rules)
            click.echo(f"Installed udev rules ({len(devices)} devices)")
            note = device_group_note()
            if note:
                click.echo(f"Note: {note}.", err=True)
        except PermissionError:
            click.echo("Error: Permission denied. Try with sudo.", err=True)
            sys.exit(1)

        if reload:
            if reload_udev():
                click.echo("Udev rules reloaded")
            else:
                click.echo("Warning: Failed to reload udev rules", err=True)
    else:
        click.echo(rules)


@serial_group.command("capture")
@click.argument("port_name")
@click.option(
    "--timeout",
    "-t",
    type=float,
    default=15.0,
    help="Max seconds to capture (default: 15)",
)
@click.option(
    "--until",
    "-u",
    "until_pattern",
    help="Stop when this regex pattern matches a line",
)
@click.option(
    "--tail",
    "-n",
    type=click.IntRange(min=0),
    help="Return only the last N lines",
)
@click.pass_context
def serial_capture_cmd(
    ctx: click.Context,
    port_name: str,
    timeout: float,
    until_pattern: str | None,
    tail: int | None,
) -> None:
    """Capture serial output from a port.

    PORT_NAME is a port alias or SBC name (defaults to console port).
    Captures output until timeout or pattern match.

    \b
    Examples:
      labctl serial capture pi-5-1-console --timeout 15
      labctl serial capture pi-5-1 --until "slmos>" --timeout 30
      labctl serial capture pi-5-1 --until "slmos>" --tail 20
    """
    from labctl.serial.capture import capture_serial_output, resolve_port

    manager = _get_manager(ctx)

    try:
        port = resolve_port(manager, port_name)
    except ValueError as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)

    if not port.tcp_port:
        click.echo("Error: Port has no TCP port configured", err=True)
        sys.exit(1)

    try:
        result = capture_serial_output(
            tcp_host="localhost",
            tcp_port=port.tcp_port,
            timeout=timeout,
            until_pattern=until_pattern,
            tail=tail,
        )

        if result.output:
            click.echo(result.output)

        status = "pattern matched" if result.pattern_matched else "timeout"
        click.echo(
            f"\n[{result.lines} lines, {result.elapsed_seconds:.1f}s, {status}]",
            err=True,
        )

    except RuntimeError as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)


def _resolve_send_pacing(
    interbyte_delay_ms: float | None,
    chunk_size: int | None,
    chunk_delay_ms: float | None,
):
    """Validate the pacing CLI options and build a SendPacing, or None.

    Exits with an error on invalid combinations. ``--interbyte-delay-ms``
    is just chunk-size-1 pacing, so it is mutually exclusive with the
    --chunk-* pair; the chunk pair must be given together.
    """
    from labctl.serial.capture import SendPacing

    has_interbyte = interbyte_delay_ms is not None
    has_chunk = chunk_size is not None or chunk_delay_ms is not None

    if has_interbyte and has_chunk:
        click.echo(
            "Error: --interbyte-delay-ms cannot be combined with "
            "--chunk-size/--chunk-delay-ms",
            err=True,
        )
        sys.exit(1)

    if has_interbyte:
        if interbyte_delay_ms <= 0:
            click.echo("Error: --interbyte-delay-ms must be positive", err=True)
            sys.exit(1)
        return SendPacing(chunk_size=1, delay_ms=interbyte_delay_ms)

    if has_chunk:
        if chunk_size is None or chunk_delay_ms is None:
            click.echo(
                "Error: --chunk-size and --chunk-delay-ms must be used together",
                err=True,
            )
            sys.exit(1)
        if chunk_size <= 0:
            click.echo("Error: --chunk-size must be positive", err=True)
            sys.exit(1)
        if chunk_delay_ms <= 0:
            click.echo("Error: --chunk-delay-ms must be positive", err=True)
            sys.exit(1)
        return SendPacing(chunk_size=chunk_size, delay_ms=chunk_delay_ms)

    return None


@serial_group.command("send")
@destructive_command("Send to a running board's console")
@claim_checked("port_name", resolve=_port_sbc_name)
@click.argument("port_name")
@click.argument("data")
@click.option(
    "--raw",
    is_flag=True,
    help="Send the data as given, without appending CRLF (\\r\\n)",
)
@click.option(
    "--capture",
    "-c",
    "capture_timeout",
    type=float,
    help="Capture response for N seconds after sending",
)
@click.option(
    "--until",
    "-u",
    "capture_until",
    help="Stop capture when this regex pattern matches",
)
@click.option(
    "--interbyte-delay-ms",
    type=float,
    help="Pace the send one byte at a time, pausing N ms between bytes "
    "(avoids receiver RX-FIFO overrun). Mutually exclusive with "
    "--chunk-size/--chunk-delay-ms.",
)
@click.option(
    "--chunk-size",
    type=int,
    help="Pace the send in slices of B bytes (use with --chunk-delay-ms).",
)
@click.option(
    "--chunk-delay-ms",
    type=float,
    help="Pause N ms between chunks (use with --chunk-size).",
)
@click.pass_context
def serial_send_cmd(
    ctx: click.Context,
    port_name: str,
    data: str,
    raw: bool,
    capture_timeout: float | None,
    capture_until: str | None,
    interbyte_delay_ms: float | None,
    chunk_size: int | None,
    chunk_delay_ms: float | None,
) -> None:
    """Send data to a serial port.

    PORT_NAME is a port alias or SBC name (defaults to console port).
    DATA is sent as UTF-8 followed by CRLF unless --raw. Backslash escapes
    are not interpreted: use the shell's $'...' quoting for control bytes.
    --until applies only with --capture.

    \b
    Examples:
      labctl serial send pi-5-1-console "help"
      labctl serial send pi-5-1 --raw $'ABCD\\r\\n'
      labctl serial send pi-5-1 "help" --capture 5
      labctl serial send pi-5-1 "help" --capture 5 --until ">"
      labctl serial send pi-5-1 "help" --interbyte-delay-ms 2
      labctl serial send pi-5-1 "help" --chunk-size 16 --chunk-delay-ms 50
    """
    from labctl.serial.capture import port_target, resolve_port, send_serial_data

    pacing = _resolve_send_pacing(interbyte_delay_ms, chunk_size, chunk_delay_ms)

    manager = _get_manager(ctx)

    try:
        port = resolve_port(manager, port_name)
    except ValueError as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)

    if not port.tcp_port:
        click.echo("Error: Port has no TCP port configured", err=True)
        sys.exit(1)

    try:
        result = send_serial_data(
            tcp_host="localhost",
            tcp_port=port.tcp_port,
            data=data,
            newline=not raw,
            capture_timeout=capture_timeout,
            capture_until=capture_until,
            pacing=pacing,
            target=port_target(manager, port),
        )

        if result.capture and result.capture.output:
            click.echo(result.capture.output)
            status = "pattern matched" if result.capture.pattern_matched else "timeout"
            click.echo(
                f"\n[{result.capture.lines} lines, "
                f"{result.capture.elapsed_seconds:.1f}s, {status}]",
                err=True,
            )
        else:
            click.echo(f"Sent {result.bytes_sent} bytes")

    except RuntimeError as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)


@serial_group.command("expect-send")
@destructive_command("Send to a running board's console once a pattern appears")
@claim_checked("port_name", resolve=_port_sbc_name)
@click.argument("port_name")
@click.argument("expect")
@click.argument("data", required=False, default="")
@click.option(
    "--key",
    "-k",
    "keys",
    multiple=True,
    help="Named key to send after DATA (F11, ESC, Enter, Ctrl-C, ...); repeatable",
)
@click.option("--hex", "data_hex", help='Send these raw bytes, e.g. "1b5b32337e"')
@click.option(
    "--raw",
    is_flag=True,
    help="Send DATA as given, without appending CRLF (keys and hex never get one)",
)
@click.option(
    "--within-ms",
    type=float,
    default=500.0,
    show_default=True,
    help="Deadline from the match to the first byte sent",
)
@click.option(
    "--expect-timeout",
    "-t",
    type=float,
    default=90.0,
    show_default=True,
    help="Give up after N seconds without a match, sending nothing",
)
@click.option(
    "--capture",
    "-c",
    "capture_timeout",
    type=float,
    help="Capture response for N seconds after sending",
)
@click.option(
    "--until",
    "-u",
    "capture_until",
    help="Stop that capture when this regex pattern matches",
)
@click.pass_context
def serial_expect_send_cmd(
    ctx: click.Context,
    port_name: str,
    expect: str,
    data: str,
    keys: tuple[str, ...],
    data_hex: str | None,
    raw: bool,
    within_ms: float,
    expect_timeout: float,
    capture_timeout: float | None,
    capture_until: str | None,
) -> None:
    """Wait for a pattern on a serial console, then send at once.

    PORT_NAME is a port alias or SBC name (defaults to console port).
    EXPECT is a regex matched per line, also on a line that hasn't ended
    yet. For prompts that take input only for a moment. Start it before the
    power cycle, or right after it. Past the --within-ms deadline the data
    is sent all the same, with a warning. Exits with 1 if nothing was sent.

    \b
    Examples:
      labctl serial expect-send nano-2 "F11 +to enter" -k F11 -k F11 --capture 8
      labctl serial expect-send pi-5-1 "stop autoboot" -k Ctrl-C
      labctl serial expect-send pi-5-1 "login:" root --capture 5 --until "Password"
    """
    from labctl.serial.capture import (
        check_board,
        port_moved,
        port_target,
        resolve_port,
    )
    from labctl.serial.expect import ExpectSend, NotSentError, listen, stop_listening

    try:
        job = ExpectSend.build(
            expect=expect,
            data=data,
            newline=False if raw else None,
            keys=list(keys) or None,
            data_hex=data_hex,
            within_ms=within_ms,
            expect_timeout=expect_timeout,
            capture_timeout=capture_timeout,
            capture_until=capture_until,
        )
    except ValueError as e:
        raise click.UsageError(str(e))

    manager = _get_manager(ctx)

    try:
        port = resolve_port(manager, port_name)
    except ValueError as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)

    if not port.tcp_port:
        click.echo("Error: Port has no TCP port configured", err=True)
        sys.exit(1)

    sbc = manager.get_sbc(port.sbc_id) if port.sbc_id else None
    # Renews the user's claim during the wait, and stops it when that is
    # lost or someone else claims the board.
    keepalive = (
        _sdwire_read_keepalive(ctx, manager, sbc.name, sbc_id=sbc.id) if sbc else None
    )
    target = port_target(manager, port)

    def conflict(name: str):
        target.sbc_name = name
        if ctx.params.get("override_claim"):
            return None  # the keepalive knows which claims were overridden
        return _cli_claim_conflict(ctx, name, probe=True)

    def lost(strict: bool) -> str | None:
        moved = port_moved(manager, port, strict=strict)
        if moved or keepalive is None:
            return moved
        return keepalive.checkpoint()

    def refusal(sending: bool) -> None:
        try:
            if sending and sbc:  # this one can't be missed
                claim = check_board(manager, sbc.id, conflict)
                if claim is not None:
                    raise NotSentError(
                        "sbc_claimed",
                        f"'{claim.sbc_name}' is now claimed by '{_holder(claim)}'",
                    )
            # Last: a board that is deleted takes its port with it.
            moved = port_moved(manager, port, strict=sending)
        except NotSentError:
            raise
        except Exception as e:  # e.g. a busy database: don't send
            raise NotSentError(
                "claim_unchecked", f"The claim and port couldn't be checked: {e}"
            ) from e
        if moved:
            raise NotSentError("stopped", moved)
        reason = keepalive.checkpoint() if keepalive is not None else None
        if reason:
            raise NotSentError("claim_lost", str(reason))

    try:
        console = listen("localhost", port.tcp_port)
        try:
            result = job.run(console, refusal=refusal, lost=lost, target=target)
        finally:
            stop_listening(console)
    except NotSentError as e:
        if e.details.get("last_output"):
            click.echo(e.details["last_output"])
        click.echo(f"Error: {e}. Nothing was sent.", err=True)
        sys.exit(1)
    except RuntimeError as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)
    finally:
        if keepalive is not None:
            keepalive.stop()

    if result.output_before_send:
        click.echo(result.output_before_send)
    if result.capture and result.capture.output:
        click.echo(result.capture.output)
    click.echo(
        f"[matched {result.matched_line!r} after {result.waited_seconds:.1f}s; "
        f"sent {result.bytes_sent} bytes {result.send_delay_ms:.1f} ms later]",
        err=True,
    )
    if not result.deadline_met:
        click.echo(f"Warning: sent after the {within_ms:g} ms deadline", err=True)
    if result.capture:
        status = "pattern matched" if result.capture.pattern_matched else "timeout"
        click.echo(
            f"[{result.capture.lines} lines, "
            f"{result.capture.elapsed_seconds:.1f}s, {status}]",
            err=True,
        )
        if result.capture_ended:
            click.echo(
                f"Warning: the capture ended early: {result.capture_ended}", err=True
            )


@main.group("port")
def port_group() -> None:
    """Manage serial port assignments."""
    pass


@port_group.command("assign")
@override_claim_option
@click.argument("sbc_name")
@click.argument("port_type", type=click.Choice([t.value for t in PortType]))
@click.argument("device", required=False, default=None)
@click.option(
    "--tcp-port",
    "-t",
    type=click.IntRange(1, 65535),
    help=(
        "TCP port (default: one above the highest in use, at least "
        "serial.base_tcp_port)"
    ),
)
@click.option(
    "--baud",
    "-b",
    type=int,
    default=115200,
    help="Baud rate (default: 115200; serial.default_baud is not used here)",
)
@click.option("--alias", "-a", help="Human-friendly name for this assignment")
@click.option(
    "--serial-device",
    "-s",
    "serial_device_name",
    help="Name of a registered serial device (auto-sets device path)",
)
@click.pass_context
def port_assign_cmd(
    ctx: click.Context,
    sbc_name: str,
    port_type: str,
    device: str | None,
    tcp_port: int | None,
    baud: int,
    alias: str | None,
    serial_device_name: str | None,
    override_claim: bool,
) -> None:
    """Assign a serial port to an SBC.

    DEVICE is the device path (e.g. /dev/lab/port-1). If --serial-device is
    given, the device path is derived automatically.
    """
    manager = _get_manager(ctx)
    config: Config = ctx.obj["config"]

    sbc = manager.get_sbc_by_name(sbc_name)
    if not sbc:
        click.echo(f"Error: SBC '{sbc_name}' not found", err=True)
        sys.exit(1)

    serial_device_id = None
    if serial_device_name:
        sd = manager.get_serial_device_by_name(serial_device_name)
        if not sd:
            click.echo(
                f"Error: Serial device '{serial_device_name}' not found", err=True
            )
            sys.exit(1)
        serial_device_id = sd.id
        if not device:
            device = str(config.serial.dev_dir / sd.name)

    if not device:
        click.echo(
            "Error: DEVICE argument is required (or use --serial-device)", err=True
        )
        sys.exit(1)

    _port_assign_claim_check(
        ctx,
        sbc_name,
        override_claim,
        device_path=device,
        serial_device_id=serial_device_id,
    )

    try:
        port = manager.assign_serial_port(
            sbc_id=sbc.id,
            port_type=PortType(port_type),
            device_path=device,
            tcp_port=tcp_port,
            baud_rate=baud,
            alias=alias,
            serial_device_id=serial_device_id,
        )
        alias_str = f" as '{alias}'" if alias else ""
        click.echo(
            f"Assigned {port_type} port to {sbc_name}{alias_str}: "
            f"{device} (tcp:{port.tcp_port})"
        )
    except ValueError as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)


@port_group.command("remove")
@destructive_command("Remove the serial port assignment")
@claim_checked(shared=False)
@click.argument("sbc_name")
@click.argument("port_type", type=click.Choice([t.value for t in PortType]))
@click.pass_context
def port_remove_cmd(ctx: click.Context, sbc_name: str, port_type: str) -> None:
    """Remove a serial port assignment."""
    manager = _get_manager(ctx)

    sbc = manager.get_sbc_by_name(sbc_name)
    if not sbc:
        click.echo(f"Error: SBC '{sbc_name}' not found", err=True)
        sys.exit(1)

    if manager.remove_serial_port(sbc.id, PortType(port_type)):
        click.echo(f"Removed {port_type} port from {sbc_name}")
    else:
        click.echo(f"No {port_type} port assigned to {sbc_name}")


@port_group.command("list")
@click.option(
    "--unassigned",
    "-u",
    is_flag=True,
    help="Also show unassigned /dev/lab/* devices",
)
@click.pass_context
def port_list_cmd(ctx: click.Context, unassigned: bool) -> None:
    """List all serial port assignments."""
    manager = _get_manager(ctx)
    config: Config = ctx.obj["config"]

    ports = manager.list_serial_ports()

    # Get SBC names for display
    sbc_names = {}
    for sbc in manager.list_sbcs():
        sbc_names[sbc.id] = sbc.name

    # Get assigned device paths
    assigned_devices = {p.device_path for p in ports}

    if ports:
        click.echo(
            f"{'SBC':<15} {'TYPE':<10} {'ALIAS':<18} "
            f"{'DEVICE':<25} {'TCP':<8} {'BAUD':<10}"
        )
        click.echo("-" * 86)

        for port in ports:
            sbc_name = sbc_names.get(port.sbc_id, f"#{port.sbc_id}")
            tcp = str(port.tcp_port) if port.tcp_port else "-"
            alias = port.alias or "-"
            line = f"{sbc_name:<15} {port.port_type.value:<10} {alias:<18} "
            line += f"{port.device_path:<25} {tcp:<8} {port.baud_rate:<10}"
            click.echo(line)
    else:
        click.echo(
            "No serial ports assigned. Use 'labctl port assign' to assign ports."
        )

    # Show unassigned devices
    if unassigned:
        dev_dir = config.serial.dev_dir
        unassigned_devices = []

        if dev_dir.exists():
            for entry in sorted(dev_dir.iterdir()):
                if entry.is_symlink():
                    device_path = str(entry)
                    if device_path not in assigned_devices:
                        # Get target for display
                        target = os.readlink(entry)
                        if not target.startswith("/"):
                            target = str((entry.parent / target).resolve())
                        unassigned_devices.append(
                            {"name": entry.name, "path": device_path, "target": target}
                        )

        if unassigned_devices:
            click.echo(f"\nUnassigned devices in {dev_dir}/:")
            click.echo(f"{'NAME':<25} {'TARGET':<20}")
            click.echo("-" * 45)
            for dev in unassigned_devices:
                click.echo(f"{dev['name']:<25} {dev['target']:<20}")
        else:
            click.echo(f"\nNo unassigned devices in {dev_dir}/")


# --- Network Address Commands ---


@main.group("network")
def network_group() -> None:
    """Manage network address assignments."""
    pass


@network_group.command("set")
@claim_checked(shared=False)
@click.argument("sbc_name")
@click.argument("address_type", type=click.Choice([t.value for t in AddressType]))
@click.argument("ip_address")
@click.option("--mac", "-m", help="MAC address")
@click.option("--hostname", "-h", help="Hostname")
@click.pass_context
def network_set_cmd(
    ctx: click.Context,
    sbc_name: str,
    address_type: str,
    ip_address: str,
    mac: str | None,
    hostname: str | None,
) -> None:
    """Set a network address for an SBC."""
    manager = _get_manager(ctx)

    sbc = manager.get_sbc_by_name(sbc_name)
    if not sbc:
        click.echo(f"Error: SBC '{sbc_name}' not found", err=True)
        sys.exit(1)

    manager.set_network_address(
        sbc_id=sbc.id,
        address_type=AddressType(address_type),
        ip_address=ip_address,
        mac_address=mac,
        hostname=hostname,
    )
    click.echo(f"Set {address_type} address for {sbc_name}: {ip_address}")


@network_group.command("remove")
@destructive_command("Remove the network address")
@claim_checked(shared=False)
@click.argument("sbc_name")
@click.argument("address_type", type=click.Choice([t.value for t in AddressType]))
@click.pass_context
def network_remove_cmd(ctx: click.Context, sbc_name: str, address_type: str) -> None:
    """Remove a network address from an SBC."""
    manager = _get_manager(ctx)

    sbc = manager.get_sbc_by_name(sbc_name)
    if not sbc:
        click.echo(f"Error: SBC '{sbc_name}' not found", err=True)
        sys.exit(1)

    if manager.remove_network_address(sbc.id, AddressType(address_type)):
        click.echo(f"Removed {address_type} address from {sbc_name}")
    else:
        click.echo(f"No {address_type} address assigned to {sbc_name}")


# --- ser2net Commands ---


@main.group("ser2net")
def ser2net_group() -> None:
    """Manage ser2net configuration."""
    pass


def _ser2net_write_hint(path: str) -> str:
    """What to do about a permission error writing the ser2net config."""
    etc = path == "/etc/ser2net.yaml"
    try:
        os.lstat(path)
    except FileNotFoundError:
        if os.path.isdir(os.path.dirname(path)):
            # Really absent, in a directory we reach but can't add to.
            return (
                "it doesn't exist yet and you can't create files in its "
                "directory: create it with `sudo labctl ser2net generate "
                "--install`, then "
                + (
                    "rerun install-services.sh or update.sh to make it "
                    "group-writable"
                    if etc
                    else "make it writable for you"
                )
            )
        return "its directory couldn't be reached: fix access to it, or use sudo"
    except OSError:
        # EACCES on the way: whether it exists can't be told.
        return "the path couldn't be reached: fix access to it, or use sudo"
    if etc:
        return (
            "join the labctl group, which install-services.sh and update.sh "
            "make it writable by (rerun one if the file was created after the "
            "install), or use sudo"
        )
    return "make it writable for you, or use sudo"


def _ser2net_install_failed(path: str, e: Exception, saved: list[str]) -> None:
    """Report a failure to write the ser2net config (and any TCP ports
    already saved), then exit 1."""
    if isinstance(e, PermissionError):
        click.echo(
            f"Error: permission denied writing {path}; {_ser2net_write_hint(path)}.",
            err=True,
        )
    else:
        why = getattr(e, "strerror", None) or e
        click.echo(f"Error: not writing {path}: {why}", err=True)
    _report_saved_ports(saved)
    sys.exit(1)


def _report_saved_ports(saved: list[str]) -> None:
    if saved:
        click.echo(
            "These TCP ports were already saved (kept in the database): "
            + ", ".join(saved),
            err=True,
        )


@ser2net_group.command("generate")
@override_claim_option
@click.option(
    "--output",
    "-o",
    type=click.Path(path_type=Path),
    help="Output file (default: stdout)",
)
@click.option(
    "--install",
    is_flag=True,
    help=(
        "Write the config to ser2net.config_file (default /etc/ser2net.yaml): "
        "atomically when labctl can create files in its directory, otherwise "
        "rewritten in place; refuses a symlink or hard link there. First "
        "saves a TCP port for any port that has none; refuses (writing "
        "nothing) if such a port's board, or a board sharing its console "
        "device, is claimed by another user, unless --override-claim. A port "
        "whose save fails is left out, and the command exits 1."
    ),
)
@click.pass_context
def ser2net_generate_cmd(
    ctx: click.Context, output: Path | None, install: bool, override_claim: bool
) -> None:
    """Generate ser2net configuration from database.

    A port with no TCP port recorded: with --install it is assigned one
    and saved, exactly as `port assign` without -t would (one above the
    highest in use, at least serial.base_tcp_port), with the same claim
    checks. If `port assign` would refuse any of them (another user's
    claim on its board or on a board sharing its console device), nothing
    is saved or written: leaving such a port out would change a claimed
    board's console. --override-claim assigns them anyway (recorded in
    the activity log). A port whose save fails is left out of the config,
    which is still written, and the command then exits 1. Without
    --install such ports are left out and the number each would get is
    shown; nothing is saved.
    """
    config: Config = ctx.obj["config"]
    manager = _get_manager(ctx)

    # Get all serial ports from database
    db_ports = manager.list_serial_ports()

    if not db_ports:
        click.echo("No serial ports configured. Use 'labctl port assign' first.")
        return

    # Get SBC names for connection naming
    sbc_names = {}
    for sbc in manager.list_sbcs():
        sbc_names[sbc.id] = sbc.name

    def label(db_port) -> str:
        sbc_name = sbc_names.get(db_port.sbc_id, f"sbc{db_port.sbc_id}")
        return f"{sbc_name} {db_port.port_type.value} ({db_port.device_path})"

    # Ports without a TCP port: saved through the same path as `port
    # assign` with --install; otherwise only reported, so no number that
    # isn't saved ends up in a config.
    missing = [p for p in db_ports if not p.tcp_port]
    failed = 0  # ports left out after a failed save
    saved_ports: list[str] = []  # "<port> -> <tcp port>", for error reports
    if install:
        # Saving a TCP port changes the board's configuration: the checks
        # `port assign` makes. A claimed board's port can't just be left
        # out either (that changes its console), so refuse before saving
        # or writing anything, unless --override-claim.
        def check(db_port, *, probe):
            sbc_name = sbc_names.get(db_port.sbc_id)
            if not sbc_name:
                return None
            return _port_assign_claim_check(
                ctx,
                sbc_name,
                override_claim,
                device_path=db_port.device_path,
                serial_device_id=db_port.serial_device_id,
                probe=probe,
            )

        # Nothing is saved unless the config can then be written.
        ser2net_path = str(config.ser2net.config_file)
        try:
            check_ser2net_config_writable(ser2net_path)
        except (OSError, ValueError) as e:
            _ser2net_install_failed(ser2net_path, e, [])

        blocked = [(p, c) for p in missing if (c := check(p, probe=True))]
        if blocked and not override_claim:
            recorded: set = set()
            for db_port, claim in blocked:
                sbc_name = sbc_names.get(db_port.sbc_id)
                holder_board = claim.sbc_name or sbc_name
                via = (
                    ""
                    if holder_board == sbc_name
                    else f" (it shares hardware with '{sbc_name}')"
                )
                if sbc_name not in recorded:  # once per board
                    recorded.add(sbc_name)
                    _record_cli_refusal(sbc_name, claim)
                click.echo(
                    f"  {label(db_port)}: '{holder_board}' is claimed by "
                    f"'{_holder(claim)}'{via}",
                    err=True,
                )
            click.echo(
                "Error: nothing installed: these ports have no TCP port, and "
                "leaving them out would change claimed boards' consoles. "
                "Pass --override-claim (recorded in the activity log), or "
                "have the holder run `labctl port assign`.",
                err=True,
            )
            sys.exit(1)
        for listed in missing:
            # Read the row again: it may have been removed, or given a TCP
            # port, since it was listed; save from its current values.
            db_port = manager.get_serial_port(listed.sbc_id, listed.port_type)
            if db_port is None or db_port.tcp_port:
                why = (
                    "it was removed"
                    if db_port is None
                    else f"it has TCP port {db_port.tcp_port} now"
                )
                click.echo(f"skipped {label(listed)}: {why}", err=True)
                continue
            # The full `port assign` check at save time too: a claim taken
            # since the probe above still refuses (and an override is
            # announced and recorded). A refusal stops here.
            try:
                check(db_port, probe=False)
            except SystemExit:
                _report_saved_ports(saved_ports)
                raise
            try:
                saved = manager.assign_serial_port(
                    sbc_id=db_port.sbc_id,
                    port_type=db_port.port_type,
                    device_path=db_port.device_path,
                    tcp_port=None,
                    baud_rate=db_port.baud_rate,
                    alias=db_port.alias,
                    serial_device_id=db_port.serial_device_id,
                )
            except Exception as e:  # noqa: BLE001 - one port, keep going
                click.echo(
                    f"skipped {label(db_port)}: no TCP port saved: {e}", err=True
                )
                failed += 1
                continue
            saved_ports.append(f"{label(db_port)} -> {saved.tcp_port}")
            click.echo(f"Assigned TCP port {saved.tcp_port} to {label(db_port)}")
        if missing:
            db_ports = manager.list_serial_ports()
    elif missing:
        would = manager.next_tcp_port()
        for db_port in missing:
            note = f"TCP port {would}" if would <= 65535 else "no TCP port (none left)"
            click.echo(
                f"Would assign {note} to {label(db_port)}; left out of this "
                "config (--install assigns and saves it)",
                err=True,
            )
            would += 1

    # Convert to Ser2NetPort objects
    ports = []
    for db_port in db_ports:
        if not db_port.tcp_port:
            continue
        sbc_name = sbc_names.get(db_port.sbc_id, f"sbc{db_port.sbc_id}")
        port_name = db_port.alias or f"{sbc_name}-{db_port.port_type.value}"

        ports.append(
            Ser2NetPort(
                name=port_name,
                device=db_port.device_path,
                tcp_port=db_port.tcp_port,
                baud=db_port.baud_rate,
            )
        )

    # Generate config
    config_content = generate_ser2net_config(ports)

    if install:
        ser2net_path = str(config.ser2net.config_file)
        try:
            write_ser2net_config(ser2net_path, config_content)
        except (OSError, ValueError) as e:
            _ser2net_install_failed(ser2net_path, e, saved_ports)
        click.echo(f"Installed ser2net config to {ser2net_path}")
        click.echo("Run 'labctl ser2net reload' to apply changes")
        if failed:
            click.echo(
                f"Error: {failed} port(s) skipped after an error (above); the "
                "config was written without them.",
                err=True,
            )
            sys.exit(1)
    elif output:
        output.write_text(config_content)
        click.echo(f"Wrote ser2net config to {output}")
    else:
        click.echo(config_content)


@ser2net_group.command("reload")
@click.pass_context
def ser2net_reload_cmd(ctx: click.Context) -> None:
    """Reload ser2net service."""
    for use_sudo in (False, True):
        try:
            prefix = ["sudo"] if use_sudo else []
            result = subprocess.run(
                [*prefix, "systemctl", "restart", "ser2net"],
                capture_output=True,
                text=True,
            )
            if result.returncode == 0:
                click.echo("ser2net service restarted successfully")
                return
            elif not use_sudo and "Permission" in (result.stderr or ""):
                continue  # Retry with sudo
            else:
                click.echo(f"Error restarting ser2net: {result.stderr}", err=True)
                sys.exit(1)
        except FileNotFoundError:
            click.echo("Error: systemctl not found", err=True)
            sys.exit(1)


# --- Plug Assignment Commands ---


@main.group("plug")
def plug_group() -> None:
    """Manage power plug assignments."""
    pass


@plug_group.command("assign")
@override_claim_option
@click.argument("sbc_name")
@click.argument("plug_type", type=click.Choice([t.value for t in PlugType]))
@click.argument("address")
@click.option(
    "--index",
    "-i",
    type=click.IntRange(min=1),
    default=1,
    help="Outlet index for multi-relay devices (default: 1)",
)
@click.pass_context
def plug_assign_cmd(
    ctx: click.Context,
    sbc_name: str,
    plug_type: str,
    address: str,
    index: int,
    override_claim: bool,
) -> None:
    """Assign a power plug to an SBC."""
    manager = _get_manager(ctx)

    sbc = manager.get_sbc_by_name(sbc_name)
    if not sbc:
        click.echo(f"Error: SBC '{sbc_name}' not found", err=True)
        sys.exit(1)

    _check_shared_hardware_cli(
        ctx, sbc_name, override_claim, plug=(plug_type, address, index)
    )
    _check_claim_cli(ctx, sbc_name, override_claim, shared=False)

    manager.assign_power_plug(
        sbc_id=sbc.id,
        plug_type=PlugType(plug_type),
        address=address,
        plug_index=index,
    )
    idx_str = f"[{index}]" if index > 1 else ""
    click.echo(f"Assigned {plug_type} plug to {sbc_name}: {address}{idx_str}")


@plug_group.command("remove")
@destructive_command("Remove the power plug assignment")
@claim_checked(shared=False)
@click.argument("sbc_name")
@click.pass_context
def plug_remove_cmd(ctx: click.Context, sbc_name: str) -> None:
    """Remove power plug assignment from an SBC."""
    manager = _get_manager(ctx)

    sbc = manager.get_sbc_by_name(sbc_name)
    if not sbc:
        click.echo(f"Error: SBC '{sbc_name}' not found", err=True)
        sys.exit(1)

    if manager.remove_power_plug(sbc.id):
        click.echo(f"Removed power plug from {sbc_name}")
    else:
        click.echo(f"No power plug assigned to {sbc_name}")


# --- Power Control Commands ---


@main.group("power")
def power_group() -> None:
    """Control power to SBCs."""
    pass


def _get_power_controller(manager: ResourceManager, sbc_name: str) -> tuple:
    """Get power controller for an SBC. Returns (controller, sbc) or exits on error."""
    sbc = manager.get_sbc_by_name(sbc_name)
    if not sbc:
        click.echo(f"Error: SBC '{sbc_name}' not found", err=True)
        sys.exit(1)

    if not sbc.power_plug:
        click.echo(f"Error: No power plug assigned to '{sbc_name}'", err=True)
        click.echo("Use 'labctl plug assign' to assign a power plug first.")
        sys.exit(1)

    try:
        controller = PowerController.from_plug(sbc.power_plug)
        return controller, sbc
    except ValueError as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)


@power_group.command("on")
@claim_checked()
@click.argument("sbc_name")
@click.option(
    "--no-wait",
    is_flag=True,
    help=(
        "Don't wait out the rest of the cycle delay when the outlet was "
        "switched off less than that long ago; the activity stream records "
        "how much was left."
    ),
)
@click.option(
    "--reason",
    "-r",
    default=None,
    help="Why the wait is skipped (with --no-wait), for the activity stream.",
)
@click.pass_context
def power_on_cmd(
    ctx: click.Context, sbc_name: str, no_wait: bool, reason: str | None
) -> None:
    """Turn power on for an SBC.

    Consults pre_power bindings: every binding with sample_phase=pre_power,
    on this SBC and on any board sharing its plug outlet, is driven to its
    desired_state before power is applied. The relays are checked first;
    if any can't be reached or set, power is not switched on rather than
    booting without the strap.

    If labctl switched the outlet off less than its cycle delay ago (the
    one `power cycle` waits between off and on: the largest stored delay
    of the boards on the outlet, 3 s for one with none), it waits for the
    rest first and says how long; --no-wait skips that.
    """
    from labctl.actuators.runtime import (
        ActuationError,
        ClaimLostDuringWait,
        OutletWait,
        power_on_with_bindings,
    )

    if reason is not None and not no_wait:
        raise click.UsageError("--reason goes with --no-wait")
    manager = _get_manager(ctx)
    controller, sbc = _get_power_controller(manager, sbc_name)

    click.echo(f"Powering on {sbc_name}...")
    wait = OutletWait()
    try:
        with _cli_claim_keepalive(ctx, sbc_name):
            ok = power_on_with_bindings(
                manager,
                sbc,
                controller,
                no_wait=no_wait,
                reason=reason,
                wait=wait,
                on_wait=_echo_outlet_wait,
                after_wait=_claim_still_free(ctx, sbc_name),
            )
        if ok:
            note = wait.note()
            click.echo(f"Power ON: {sbc_name}" + (f" ({note})" if note else ""))
        else:
            click.echo(f"Error: Failed to power on {sbc_name}", err=True)
            sys.exit(1)
    except ClaimLostDuringWait as e:
        _refuse_claimed(sbc_name, e.refusal)
    except ActuationError as e:
        # A strap couldn't be applied; power wasn't switched.
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)
    except RuntimeError as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)


def _claim_still_free(ctx: click.Context, sbc_name: str, override: bool | None = None):
    """An ``after_wait`` for power_on_with_bindings: after a power-on's wait
    (#141), refuse if another user claimed the board (or one sharing its
    hardware) meanwhile (#143). With --override-claim, nothing to check."""
    if override is None:
        override = bool(ctx.params.get("override_claim"))

    def check():
        if override:
            return
        from labctl.actuators.runtime import ClaimLostDuringWait

        claim = _cli_claim_conflict(ctx, sbc_name)
        if claim is not None:
            raise ClaimLostDuringWait(sbc_name, claim)

    return check


def _cli_claim_keepalive(ctx: click.Context, sbc_name: str):
    """Renews this CLI user's own claim on ``sbc_name`` while a power-on
    waits (#141); does nothing when they hold none."""
    from labctl.core.claim_keepalive import ClaimKeepalive

    config: Config = ctx.obj["config"]
    return ClaimKeepalive(
        _get_manager(ctx),
        sbc_name,
        _cli_claim_actor(),
        enabled=config.claims.enabled,
        require_claim=False,
    )


def _echo_outlet_wait(seconds: float, delay) -> None:
    """Say why a power-on is about to sleep (#141)."""
    click.echo(
        f"Waiting {seconds:.1f}s: the outlet was switched off less than its "
        f"{delay.seconds}s cycle delay ({delay.source}) ago..."
    )


@power_group.command("off")
@destructive_command("Power off")
@claim_checked()
@click.argument("sbc_name")
@click.pass_context
def power_off_cmd(ctx: click.Context, sbc_name: str) -> None:
    """Turn power off for an SBC."""
    from labctl.actuators.runtime import power_off_board

    manager = _get_manager(ctx)
    controller, sbc = _get_power_controller(manager, sbc_name)

    click.echo(f"Powering off {sbc_name}...")
    try:
        ok = power_off_board(manager, sbc, controller)
        if ok:
            click.echo(f"Power OFF: {sbc_name}")
        else:
            click.echo(f"Error: Failed to power off {sbc_name}", err=True)
            sys.exit(1)
    except RuntimeError as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)


def _resolve_cycle_delay(manager, sbc, requested: float | None):
    """The effective power-cycle delay for an SBC: runtime's
    board_cycle_delay (a CycleDelay: the floor is the largest of the floors
    of the boards on its outlet, each its stored delay or
    ``DEFAULT_POWER_CYCLE_DELAY_SECONDS``; omitted means the floor).

    Returns ``(delay, warning)``; ``warning`` says when the requested
    value was raised to the floor (naming the board it came from), else
    None. Raises ValueError for a requested value out of range (negative
    included) and StoredCycleDelayError (a ValueError saying how to clear
    it) for an out-of-range stored one.
    """
    from labctl.actuators.runtime import board_cycle_delay

    delay = board_cycle_delay(manager, sbc, requested)
    note = delay.raised_note()
    return delay, (f"--delay {note}; using {delay.seconds}s" if note else None)


def _require_plug_or_ok(sbc, no_plug_ok: bool) -> None:
    """Exit, before anything changes (dry run too), when ``sbc`` has no
    power plug and --no-plug-ok wasn't given: its card would be taken from
    a board that may be running."""
    from labctl.sdwire.power_guard import no_plug_refusal

    if not sbc.power_plug and not no_plug_ok:
        click.echo(
            f"Error: {no_plug_refusal(sbc)}. Once you've made sure it is off, "
            "rerun with --no-plug-ok.",
            err=True,
        )
        sys.exit(1)


def _power_off_step(sbc) -> str:
    """The dry-run step for the power-off before the card is taken."""
    if sbc.power_plug:
        return f"power off {sbc.name}"
    return f"skip the power-off of {sbc.name} (no power plug; --no-plug-ok)"


def _reboot_cycle_delay(manager, sbc):
    """The delay (a runtime CycleDelay) a reboot (power cycle) of ``sbc``
    will wait, checked before anything is changed: an out-of-range stored
    delay exits."""
    from labctl.actuators.runtime import board_cycle_delay

    try:
        return board_cycle_delay(manager, sbc)
    except ValueError as e:
        click.echo(f"Error: {e}. Nothing changed.", err=True)
        sys.exit(1)


@power_group.command("cycle")
@destructive_command("Power cycle")
@claim_checked()
@click.argument("sbc_name")
@click.option(
    "--delay",
    "-d",
    type=float,
    default=None,
    help=(
        "Delay between off and on (seconds, 0-86400). If omitted, the "
        "SBC's stored value (`edit --cycle-delay`) is used, or "
        f"{DEFAULT_POWER_CYCLE_DELAY_SECONDS}s without one; with boards "
        "sharing its plug outlet, the largest of their values (each "
        f"{DEFAULT_POWER_CYCLE_DELAY_SECONDS}s without one). That value is "
        "also the minimum: smaller values (including 0) are raised to it with "
        "a warning naming its board; a negative value is an error."
    ),
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Show what would happen and change nothing.",
)
@click.pass_context
def power_cycle_cmd(
    ctx: click.Context, sbc_name: str, delay: float | None, dry_run: bool
) -> None:
    """Power cycle an SBC (off, wait, set pre_power relays, on).

    The pre_power relays (see `power on`) are checked before power-off, so
    a relay that can't be reached leaves the board running. A strap that
    fails after power-off leaves the board off.
    """
    manager = _get_manager(ctx)
    controller, sbc = _get_power_controller(manager, sbc_name)

    from labctl.actuators.runtime import (
        ActuationError,
        PrePowerCheckError,
        power_cycle_with_bindings,
    )

    try:
        effective_delay, warning = _resolve_cycle_delay(manager, sbc, delay)
    except ValueError as e:  # incl. an out-of-range stored delay
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)
    if warning:
        click.echo(f"Warning: {warning}", err=True)

    if dry_run:
        plug = sbc.power_plug
        click.echo(
            f"Dry run: would power-cycle {sbc_name} via {plug.plug_type.value} "
            f"plug {plug.address} (index {plug.plug_index}): off, wait "
            f"{effective_delay.seconds}s ({effective_delay.source}), apply "
            "pre-power bindings, on. Nothing changed."
        )
        return

    click.echo(f"Power cycling {sbc_name} (delay: {effective_delay.seconds}s)...")
    try:
        ok = power_cycle_with_bindings(manager, sbc, controller, effective_delay)
    except PrePowerCheckError as e:
        # Refused before power-off: nothing switched (recorded as an error).
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)
    except (RuntimeError, ActuationError) as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)

    if ok:
        click.echo(f"Power cycled: {sbc_name}")
    else:
        click.echo(f"Error: Failed to power cycle {sbc_name}", err=True)
        sys.exit(1)


@power_group.command("status")
@click.argument("sbc_name")
@click.pass_context
def power_status_cmd(ctx: click.Context, sbc_name: str) -> None:
    """Show power status for an SBC."""
    manager = _get_manager(ctx)
    controller, sbc = _get_power_controller(manager, sbc_name)

    try:
        state = controller.get_state()
    except RuntimeError as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)
    plug = sbc.power_plug

    click.echo(f"SBC:    {sbc_name}")
    click.echo(f"Plug:   {plug.plug_type.value} @ {plug.address}")
    if plug.plug_index > 1:
        click.echo(f"Index:  {plug.plug_index}")
    click.echo(f"State:  {state.value.upper()}")


_POWER_HINTS = {
    "no_power_plug": "Use 'labctl plug assign' to assign a power plug first.",
    "no_poller": (
        "The monitor daemon samples power: start the labctl-monitor service "
        "(or 'labctl monitor')."
    ),
}


def _power_fail(
    sbc_name: str,
    json_out: bool,
    code: str,
    message: str,
    hint: str | None = None,
    *,
    status: int = 1,
    extra: dict | None = None,
) -> NoReturn:
    """Report a power command's error and exit with ``status``: JSON on
    stdout with --json (``error`` is the code, as MCP gives it, plus
    ``extra``), else text on stderr."""
    if json_out:
        payload = {"error": code, "sbc_name": sbc_name, "message": message}
        payload.update(extra or {})
        click.echo(json.dumps(payload, indent=2))
    else:
        click.echo(f"Error: {message}", err=True)
        if hint:
            click.echo(hint, err=True)
    sys.exit(status)


def _power_error_exit(
    exc: BaseException,
    sbc_name: str,
    json_out: bool,
    *,
    status: int = 1,
    extra: dict | None = None,
) -> NoReturn:
    """Report a failed power read, window or watch by its error code."""
    from labctl.power.metering import error_code

    code = error_code(exc)[0]
    _power_fail(
        sbc_name,
        json_out,
        code,
        str(exc),
        _POWER_HINTS.get(code),
        status=status,
        extra=extra,
    )


def _power_sbc_or_fail(manager: ResourceManager, sbc_name: str, json_out: bool):
    sbc = manager.get_sbc_by_name(sbc_name)
    if not sbc:
        _power_fail(sbc_name, json_out, "sbc_not_found", f"SBC '{sbc_name}' not found")
    return sbc


# Lowercase units only: "1M" (a month?) is refused, not read as a minute.
_TIME_AGO = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([smhd])\s*$")
_TIME_AGO_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400}


def _power_time_arg(text: str | None, now) -> str | None:
    """A window time for ``power samples``: ISO-8601 text passes through
    (UTC without an offset, as ``server_time`` gives it); a time ago
    (``90s``, ``10m``, ``2h``, ``1d``) becomes the ISO time that long
    before ``now``."""
    if text is None:
        return None
    match = _TIME_AGO.match(text)
    if not match:
        return text
    from datetime import timedelta

    from labctl.power.samples import InvalidWindowError

    seconds = float(match[1]) * _TIME_AGO_SECONDS[match[2].lower()]
    try:
        return timeutil.iso(now - timedelta(seconds=seconds))
    except OverflowError:
        raise InvalidWindowError(f"{text!r} is too long ago") from None


def _power_local(iso_text: str | None, fmt: str = "%Y-%m-%d %H:%M:%S %Z") -> str:
    return timeutil.local(timeutil.from_db(iso_text), fmt) if iso_text else "-"


def _print_power_window(result: dict) -> None:
    """``power samples`` / ``power measure`` output for people."""
    click.echo(f"SBC:       {result['sbc_name']}")
    window = (
        f"{_power_local(result['since'])} to {_power_local(result['until'])}"
        f" ({result['window_seconds']:g} s)"
    )
    if result.get("until_clipped"):
        window += ", end clipped to now"
    click.echo(f"Window:    {window}")
    energy = result.get("energy_joules")
    if energy is None:
        click.echo("Energy:    none: no readings cover this window")
    else:
        click.echo(f"Energy:    {energy:.1f} J ({energy / 3600:.4f} Wh)")
        power = f"mean {result['mean_watts']:.3f} W"
        if result.get("min_watts") is not None:
            power += (
                f", min {result['min_watts']:.3f} W,"
                f" max {result['max_watts']:.3f} W"
            )
        click.echo(f"Power:     {power}")
    click.echo(
        f"Readings:  {result['sample_count']}, covering"
        f" {result['coverage'] * 100:.1f}% of the window"
    )
    if result.get("gap_count"):
        click.echo(
            f"Gaps:      {result['gap_count']}, the longest"
            f" {result['longest_gap_seconds']:.1f} s"
        )
        for gap in result.get("gaps", [])[:3]:
            click.echo(
                f"           {_power_local(gap['start'], '%H:%M:%S')} to"
                f" {_power_local(gap['end'], '%H:%M:%S')} ({gap['seconds']:.1f} s)"
            )
    poller = result.get("poller") or {}
    line = "running" if poller.get("running") else "NOT running"
    sampling = poller.get("sampling")
    if isinstance(sampling, dict) and sampling.get("state"):
        line += f"; this board: {sampling['state']}"
        if sampling.get("rate_hz"):
            line += f" at {sampling['rate_hz']:g} Hz"
        if sampling.get("watched"):
            line += " (watched)"
    click.echo(f"Poller:    {line}")
    if result.get("outlet_shared_with"):
        others = ", ".join(result["outlet_shared_with"])
        click.echo(f"Note:      the outlet also feeds {others}; they're included")
    if result.get("note"):
        click.echo(f"Note:      {result['note']}")
    if result.get("warning"):
        click.echo(f"Warning:   {result['warning']}")
    if "samples" in result:
        bucket = result.get("samples_bucket_seconds")
        heading = "Readings" + (
            f" (averaged over {bucket:g} s buckets):" if bucket else ":"
        )
        click.echo(heading)
        for point in result["samples"]:
            at = _power_local(point["at"], "%H:%M:%S.%f")[:-3]
            click.echo(f"  {at}  {point['watts']:8.3f} W")


@power_group.command("read")
@click.argument("sbc_name")
@click.option("--json", "json_out", is_flag=True, help="Print the reading as JSON")
@click.pass_context
def power_read_cmd(ctx: click.Context, sbc_name: str, json_out: bool) -> None:
    """Read the power an SBC draws now, at its plug outlet.

    Measured at the wall: it includes the power supply's loss and anything
    else on the same outlet. Needs a plug with an energy meter (a Kasa
    HS300 outlet, say).

    With --json, an error is JSON on stdout too (``error`` is the code, as
    MCP power_read gives it), and the exit status is 1.
    """
    from labctl.power.metering import read_sbc_power

    manager = _get_manager(ctx)
    sbc = _power_sbc_or_fail(manager, sbc_name, json_out)
    try:
        reading = read_sbc_power(manager, sbc)
    except Exception as e:  # every failure is reported, by its code
        _power_error_exit(e, sbc_name, json_out)

    if json_out:
        click.echo(json.dumps(reading, indent=2))
        return
    plug = reading["plug"]
    where = f"{plug['type']} @ {plug['address']}"
    if plug["index"] > 1:
        where += f" [{plug['index']}]"
    outlet = {True: "ON", False: "OFF", None: "unknown"}[reading["outlet_on"]]
    click.echo(f"SBC:    {sbc_name}")
    click.echo(f"Plug:   {where} (outlet {outlet})")
    click.echo(f"Power:  {reading['watts']:.3f} W")
    if reading["volts"] is not None:
        click.echo(f"Volts:  {reading['volts']:.3f} V")
    if reading["amps"] is not None:
        click.echo(f"Amps:   {reading['amps']:.3f} A")
    click.echo(f"At:     {timeutil.local(timeutil.from_db(reading['measured_at']))}")
    if reading.get("outlet_shared_with"):
        others = ", ".join(reading["outlet_shared_with"])
        click.echo(f"Note:   the outlet also feeds {others}; they're included")


_WINDOW_TIME_HELP = (
    "labctl's clock: ISO-8601 (UTC without an offset, as server_time gives "
    "it) or a time ago: 90s, 10m, 2h, 1d"
)


@power_group.command("samples")
@click.argument("sbc_name")
@click.option("--since", required=True, help=f"Window start: {_WINDOW_TIME_HELP}")
@click.option("--until", default=None, help="Window end (default: now); as --since")
@click.option("--samples", "show_samples", is_flag=True, help="List the readings too")
@click.option(
    "--max-samples",
    type=click.IntRange(1, 2000),
    default=200,
    show_default=True,
    help="The most readings listed (past it, averaged into equal buckets)",
)
@click.option("--json", "json_out", is_flag=True, help="Print the summary as JSON")
@click.pass_context
def power_samples_cmd(
    ctx: click.Context,
    sbc_name: str,
    since: str,
    until: str | None,
    show_samples: bool,
    max_samples: int,
    json_out: bool,
) -> None:
    """An SBC's power over a time window, from the readings the monitor
    daemon stored: energy, mean/min/max watts, and how much of the window
    the readings cover.

    The daemon reads every metered outlet about every 5 s, and a watched
    one ('labctl power watch') about 3 times a second. Energy is
    integrated over the covered time only; coverage under 100% lists the
    gaps. Windows are at most 7 days. The same summary as MCP
    power_samples (--json gives its fields; an error is JSON on stdout
    too, with exit status 1).

    \b
    Examples:
      labctl power samples pi-5-2 --since 10m
      labctl power samples pi-5-2 --since 2026-12-09T01:05:14Z \\
          --until 2026-12-09T01:06:29Z
    """
    from labctl.power.samples import sbc_window

    manager = _get_manager(ctx)
    sbc = _power_sbc_or_fail(manager, sbc_name, json_out)
    now = timeutil.now()
    try:
        result = sbc_window(
            manager,
            sbc,
            _power_time_arg(since, now),
            _power_time_arg(until, now),
            sample_interval_seconds=(
                ctx.obj["config"].power_sampling.sample_interval_seconds
            ),
            include_samples=show_samples,
            max_samples=max_samples,
        )
    except Exception as e:  # every failure is reported, by its code
        _power_error_exit(e, sbc_name, json_out)
    if json_out:
        click.echo(json.dumps(result, indent=2))
    else:
        _print_power_window(result)


@power_group.command("watch")
@click.argument("sbc_name")
@click.option(
    "--minutes",
    type=click.FloatRange(min=0),
    default=10.0,
    show_default=True,
    help="How long (at most power_sampling.max_watch_minutes; 0 stops)",
)
@click.option("--stop", is_flag=True, help="Stop your watches on the board now")
@click.option("--json", "json_out", is_flag=True, help="Print the result as JSON")
@click.pass_context
def power_watch_cmd(
    ctx: click.Context, sbc_name: str, minutes: float, stop: bool, json_out: bool
) -> None:
    """Sample an SBC's power about 3 times a second for a while, instead
    of about every 5 s: start it before a workload, then ask 'labctl power
    samples' for the window.

    Watched outlets on one strip share its query budget. Recorded in the
    activity stream; not claim-gated (it changes nothing on the board).
    --stop ends only your own watches (other callers' keep running).
    """
    from labctl.power.samples import sbc_watch

    if (
        stop
        and ctx.get_parameter_source("minutes") != click.core.ParameterSource.DEFAULT
    ):
        raise click.UsageError("--stop and --minutes don't go together")
    manager = _get_manager(ctx)
    sbc = _power_sbc_or_fail(manager, sbc_name, json_out)
    sampling = ctx.obj["config"].power_sampling
    try:
        result = sbc_watch(
            manager,
            sbc,
            0 if stop else minutes,
            max_minutes=sampling.max_watch_minutes,
            watch_hz=sampling.watch_hz,
        )
    except Exception as e:  # every failure is reported, by its code
        _power_error_exit(e, sbc_name, json_out)
    if json_out:
        click.echo(json.dumps(result, indent=2))
        return
    if "stopped" in result:
        n = result["stopped"]
        click.echo(f"Stopped {n} watch{'es' if n != 1 else ''} of yours on {sbc_name}")
    else:
        click.echo(
            f"Watching {sbc_name} at {result['watch_hz']:g} Hz until"
            f" {_power_local(result['until'])}"
        )
    click.echo(f"labctl time now: {result['server_time']}")
    if result.get("note"):
        click.echo(f"Note: {result['note']}")
    if result.get("warning"):
        click.echo(f"Warning: {result['warning']}", err=True)


#: How long ``power measure`` waits after starting its watch, for the
#: poller to pick it up (it re-reads the watches about every second).
MEASURE_WATCH_SETTLE_SECONDS = 1.5
#: Extra watch time past a ``--seconds`` run, for the readings that close it.
MEASURE_WATCH_MARGIN_SECONDS = 30.0


class _MeasureSignal(BaseException):
    """SIGTERM or SIGHUP during ``power measure`` (a BaseException, like
    KeyboardInterrupt, so only the measure's own handlers catch it)."""

    def __init__(self, signum: int):
        super().__init__(signum)
        self.signum = signum


def _measure_signal_handlers() -> dict:
    """Turn SIGTERM and SIGHUP into :class:`_MeasureSignal` (so the watch
    is ended and the summary printed); returns the old handlers. A signal
    already ignored (``nohup`` ignores SIGHUP) stays ignored, for labctl
    and for the command, which inherits that."""
    import signal

    def raise_signal(signum, _frame):
        raise _MeasureSignal(signum)

    old = {}
    for name in ("SIGTERM", "SIGHUP"):
        signum = getattr(signal, name, None)
        if signum is None:
            continue
        try:
            if signal.getsignal(signum) == signal.SIG_IGN:
                continue
            old[signum] = signal.signal(signum, raise_signal)
        except ValueError:  # not the main thread
            pass
    return old


def _ignore_interrupts() -> dict:
    """Ignore SIGINT, SIGTERM and SIGHUP for a moment (``power measure``
    ending its watch); returns the old handlers."""
    import signal

    old = {}
    for name in ("SIGINT", "SIGTERM", "SIGHUP"):
        signum = getattr(signal, name, None)
        if signum is None:
            continue
        try:
            old[signum] = signal.signal(signum, signal.SIG_IGN)
        except ValueError:  # not the main thread
            pass
    return old


def _block_interrupts():
    """Hold off SIGINT, SIGTERM and SIGHUP (they stay pending); returns
    the old mask for :func:`_unblock_interrupts`, None where signals
    can't be blocked."""
    import signal

    if not hasattr(signal, "pthread_sigmask"):
        return None
    sigs = {signal.SIGINT, signal.SIGTERM, signal.SIGHUP}
    return signal.pthread_sigmask(signal.SIG_BLOCK, sigs)


def _unblock_interrupts(mask) -> None:
    """Restore the mask: an interrupt held off is raised now."""
    import signal

    if mask is not None:
        signal.pthread_sigmask(signal.SIG_SETMASK, mask)


def _restore_signal_handlers(old: dict) -> None:
    import signal

    for signum, handler in old.items():
        signal.signal(signum, handler)


def _interrupt_status(exc: BaseException) -> int:
    """The shell's exit status for an interrupted run: 128 + the signal."""
    return 128 + exc.signum if isinstance(exc, _MeasureSignal) else 130


#: How long an interrupted ``power measure`` gives its command to stop
#: before killing it.
MEASURE_CHILD_GRACE_SECONDS = 10.0
#: Then how long a SIGTERM gets before SIGKILL.
MEASURE_CHILD_TERM_SECONDS = 5.0


def _terminal_reached_child() -> bool:
    """Whether a Ctrl-C reached ``power measure``'s command already: labctl
    (and so the command, in its group) is the foreground process group of
    a controlling terminal."""
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        try:
            if os.tcgetpgrp(stream.fileno()) == os.getpgrp():
                return True
        except (OSError, ValueError, AttributeError):  # not a terminal
            continue
    return False


def _run_measured_command(command: tuple[str, ...], json_out: bool) -> int:
    """Run ``power measure``'s command; its return code (negative: killed
    by that signal). With --json its stdout goes to stderr, so stdout
    carries only the summary.

    Interrupted, the command is stopped the way the run was: a SIGTERM or
    SIGHUP is passed on to it, and so is a SIGINT unless the command is in
    the terminal's foreground group (Ctrl-C there has reached it already,
    and many tools take a second SIGINT as "force quit"; a SIGINT sent to
    labctl alone, by `timeout -s INT` or a CI cancel, hasn't). It gets
    MEASURE_CHILD_GRACE_SECONDS to finish, then is killed. The interrupt
    is then re-raised.

    Interrupts are held off while the command starts (and unblocked in
    it), so one landing then can't leave it running unwatched."""
    import signal

    sigs = {signal.SIGINT, signal.SIGTERM, signal.SIGHUP}
    can_block = hasattr(signal, "pthread_sigmask")
    old_mask = signal.pthread_sigmask(signal.SIG_BLOCK, sigs) if can_block else None

    def unblock() -> None:
        if can_block:
            signal.pthread_sigmask(signal.SIG_SETMASK, old_mask)

    # The mask is restored on every path: with another thread running, an
    # interrupt can reach Python at any point here, not just at unblock().
    try:
        return _wait_measured_command(command, json_out, unblock, can_block)
    finally:
        unblock()


def _wait_measured_command(command, json_out, unblock, can_block) -> int:
    """_run_measured_command's start, wait and stop (see there)."""
    import signal

    proc = subprocess.Popen(
        list(command),
        stdout=2 if json_out else None,
        preexec_fn=unblock if can_block else None,  # the child's mask
    )
    try:
        unblock()  # an interrupt held off is raised here, with proc known
        return proc.wait()
    except (KeyboardInterrupt, _MeasureSignal) as e:
        try:
            signum = None
            if isinstance(e, _MeasureSignal):
                signum = e.signum
            elif not _terminal_reached_child():
                signum = signal.SIGINT
            if signum is not None:
                try:
                    proc.send_signal(signum)
                except ProcessLookupError:
                    pass
            proc.wait(timeout=MEASURE_CHILD_GRACE_SECONDS)
        except (subprocess.TimeoutExpired, KeyboardInterrupt, _MeasureSignal):
            # Still running (the interrupt may not have reached it: a
            # `kill -INT` of labctl alone, in the foreground): SIGTERM, a
            # last chance to clean up, then SIGKILL.
            try:
                proc.terminate()
                proc.wait(timeout=MEASURE_CHILD_TERM_SECONDS)
            except (subprocess.TimeoutExpired, KeyboardInterrupt, _MeasureSignal):
                proc.kill()
                proc.wait()
        raise


class _MeasureCommand(click.Command):
    """Notes what followed ``--``, so ``power measure`` can insist the
    command is there: before it, click would take the command's own
    options (``./bench --samples 10``) as labctl's."""

    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        if "--" in args:
            ctx.meta["measure_command"] = args[args.index("--") + 1 :]
        return super().parse_args(ctx, args)


#: The longest ``--seconds``: a window is at most 7 days, and the run's
#: start-up and closing readings need room in it.
MEASURE_MAX_SECONDS = 7 * 86400 - 3600


@power_group.command("measure", cls=_MeasureCommand)
@click.argument("sbc_name")
@click.argument("command", nargs=-1, type=click.UNPROCESSED)
@click.option(
    "--seconds",
    # At least 0.1 s: shorter, the window's two ends could be one instant.
    type=click.FloatRange(min=0.1, max=MEASURE_MAX_SECONDS),
    default=None,
    help="Measure for this long (instead of a command)",
)
@click.option("--samples", "show_samples", is_flag=True, help="List the readings too")
@click.option("--json", "json_out", is_flag=True, help="Print the summary as JSON")
@click.pass_context
def power_measure_cmd(
    ctx: click.Context,
    sbc_name: str,
    command: tuple[str, ...],
    seconds: float | None,
    show_samples: bool,
    json_out: bool,
) -> None:
    """Measure an SBC's energy over a run: a fixed time, or a command run
    on this host (put it after --).

    \b
    Examples:
      labctl power measure jetson-nano-1 --seconds 60
      labctl power measure jetson-nano-1 -- ssh jetson ./bench.sh

    It watches the board (about 3 readings a second), takes labctl's time
    just before and just after the run, waits for the readings that close
    the window, and prints its summary (as 'labctl power samples'). Then
    it ends the watch it started; your other watches keep running. The
    command's output passes through, and its exit status becomes this
    one's (128 + the signal when a signal killed it). Ctrl-C, SIGTERM or
    SIGHUP end the run early and still print the summary (exit status
    130, or 128 + the signal); the signal is passed on to the command
    (not a Ctrl-C at the terminal, which has reached it already), which
    gets 10 s to stop before it is killed. Pressed while it waits for the
    closing readings, Ctrl-C only stops the wait (the run's exit status
    stands); before the run starts, it is error interrupted. With --json
    the summary is JSON on stdout and the command's output goes to
    stderr; "run" has seconds or command, exit_status, signal,
    interrupted, wait_interrupted, and "watch_note" says when the watch
    ended before the run. A command that can't
    start is error command_failed (exit status 1); a window that fails
    after the run exits with the command's status when it failed.
    """
    from labctl.power.samples import poller_status, sbc_watch, sbc_window

    if bool(command) == (seconds is not None):
        raise click.UsageError("give either --seconds or a command (after --)")
    after = ctx.meta.get("measure_command") or []
    # The board name may come after -- too (`measure -- pi-5-2 ./bench`).
    if command and not (
        after[len(after) - len(command) :] == list(command)
        and len(after) - len(command) <= 1
    ):
        # Without --, click takes the command's own options as labctl's.
        raise click.UsageError(
            "put the command after --, e.g. "
            f"labctl power measure {sbc_name} -- {' '.join(command)}"
        )
    manager = _get_manager(ctx)
    sbc = _power_sbc_or_fail(manager, sbc_name, json_out)
    if sbc.power_plug is None:
        _power_fail(
            sbc_name,
            json_out,
            "no_power_plug",
            f"No power plug assigned to '{sbc_name}'",
            _POWER_HINTS["no_power_plug"],
        )
    status = poller_status(manager.db)
    if not status["running"]:
        _power_fail(
            sbc_name,
            json_out,
            "no_poller",
            "no power poller running (the monitor daemon samples power)",
            _POWER_HINTS["no_poller"],
        )
    board = status.get("status", {}).get("boards", {}).get(sbc_name)
    if isinstance(board, dict) and board.get("state") == "not_metering":
        _power_fail(
            sbc_name,
            json_out,
            "not_metering",
            board.get("message") or f"The plug outlet of '{sbc_name}' can't be metered",
        )

    sampling = ctx.obj["config"].power_sampling
    # Its own watch identity, so ending it leaves the caller's other
    # watches (a 'labctl power watch' running alongside) alone.
    from labctl.power.samples import measure_watch_id

    watcher = measure_watch_id(audit.current_actor())
    minutes = (
        sampling.max_watch_minutes
        if seconds is None
        else (seconds + MEASURE_WATCH_MARGIN_SECONDS) / 60.0
    )

    def watch(m: float) -> dict:
        return sbc_watch(
            manager,
            sbc,
            m,
            max_minutes=sampling.max_watch_minutes,
            watch_hz=sampling.watch_hz,
            requested_by=watcher,
        )

    # The poller's own interval (its heartbeat), as power_samples uses.
    interval = status.get("status", {}).get("config", {}).get("sample_interval_seconds")
    if not isinstance(interval, (int, float)) or interval <= 0:
        interval = sampling.sample_interval_seconds

    def window(since, until) -> dict:
        return sbc_window(
            manager,
            sbc,
            timeutil.iso(since),
            timeutil.iso(until),
            sample_interval_seconds=interval,
            include_samples=show_samples,
        )

    run: dict = {"seconds": seconds} if seconds is not None else {"command": command}

    def interrupted(e: BaseException, when: str) -> NoReturn:
        # No window to summarize: an error (JSON on stdout with --json).
        _power_fail(
            sbc_name,
            json_out,
            "interrupted",
            f"interrupted {when}",
            status=_interrupt_status(e),
            extra={"run": dict(run, interrupted=True)},
        )

    exit_status = 0
    watching = ran = False
    result: dict | None = None
    own_end = None
    quiet: dict = {}
    mask = None  # the signal mask before the closing wait held interrupts off
    # SIGTERM / SIGHUP (a closed terminal, a dropped ssh session) end the
    # run like Ctrl-C, so the watch is still ended rather than left at
    # the watch rate for up to max_watch_minutes.
    old_handlers = _measure_signal_handlers()
    try:
        try:
            # Set first: an interrupt after the watch is stored but before
            # watch() returns must still end it (ending none is harmless).
            watching = True
            try:
                watched = watch(minutes)
            except Exception:
                watching = False  # never started: no stray power_unwatch
                raise
            time.sleep(MEASURE_WATCH_SETTLE_SECONDS)
            since = timeutil.now()  # inside: an interrupt here is caught
        except (KeyboardInterrupt, _MeasureSignal) as e:
            interrupted(e, "before the run started")
        try:
            if seconds is not None:
                time.sleep(seconds)
            else:
                try:
                    exit_status = _run_measured_command(command, json_out)
                except OSError as e:  # not found, not executable
                    _power_fail(
                        sbc_name,
                        json_out,
                        "command_failed",
                        f"can't run {command[0]!r}: {e}",
                    )
                run["exit_status"] = exit_status
                if exit_status < 0:  # killed by a signal, as a shell says it
                    run["signal"] = -exit_status
                    exit_status = 128 - exit_status
        except (KeyboardInterrupt, _MeasureSignal) as e:
            run["interrupted"] = True
            exit_status = _interrupt_status(e)
        finally:
            # Held off until the first summary exists: another Ctrl-C
            # then only stops the wait below.
            mask = _block_interrupts()
        until = timeutil.now()
        ran = True
        # The readings just after the run close the window: wait for them
        # (power_samples says when they're still to come). Another Ctrl-C
        # stops waiting and prints what there is.
        from labctl.power.samples import max_gap_seconds, watch_end_for

        # (A failure here exits through the handler below: the mask goes
        # with the process.)
        own_end = watch_end_for(manager.db, sbc.id, watcher)
        result = window(since, until)
        try:
            _unblock_interrupts(mask)  # one held off is raised here
            deadline = time.monotonic() + max_gap_seconds(interval)
            while result.get("readings_pending") and time.monotonic() < deadline:
                time.sleep(0.5)
                result = window(since, until)
        except (KeyboardInterrupt, _MeasureSignal):
            # It only stops the wait: the run's own exit status stands.
            run["wait_interrupted"] = True
        # From here to the exit a Ctrl-C would only lose the summary.
        quiet = _ignore_interrupts()
    except Exception as e:  # every failure is reported, by its code
        # After the run, its exit status still wins (with "run" in --json).
        _power_error_exit(
            e,
            sbc_name,
            json_out,
            status=exit_status or 1,
            extra={"run": run} if ran else None,
        )
    finally:
        # Interrupts are ignored while the watch is ended, so another
        # Ctrl-C or signal can't cut it short; and the mask is restored on
        # every path (an error exit skips the wait's unblocking), with one
        # still held off dropped rather than raised here.
        ignored = _ignore_interrupts()
        try:
            _unblock_interrupts(mask)
            if watching:
                try:
                    watch(0)
                except Exception as e:  # noqa: BLE001 - the watch expires anyway
                    click.echo(f"Warning: couldn't end the watch: {e}", err=True)
        finally:
            _restore_signal_handlers(ignored)
        _restore_signal_handlers(old_handlers)

    result["run"] = run
    if own_end is not None and own_end < until:
        # Capped at max_watch_minutes, or stopped by someone else. Its own
        # key: "note" may already say the closing readings are pending.
        result["watch_note"] = (
            f"the measure's watch ended at {timeutil.iso(own_end)}, before the "
            "run did: after that the board was read about every "
            f"{interval:g} s"
        )
    # What the watch said when it started (capped, no poller).
    watch_start = {k: watched[k] for k in ("note", "warning") if watched.get(k)}
    if watch_start:
        result["watch_start"] = watch_start
    try:
        if json_out:
            click.echo(json.dumps(result, indent=2))
        else:
            if watched.get("note"):
                click.echo(f"Note:      {watched['note']}")
            if watched.get("warning"):
                click.echo(f"Warning: {watched['warning']}", err=True)
            if result.get("watch_note"):
                click.echo(f"Note:      {result['watch_note']}")
            _print_power_window(result)
            if "signal" in run:
                click.echo(f"Command:   killed by signal {run['signal']}")
            elif "exit_status" in run:
                click.echo(f"Command:   exit status {run['exit_status']}")
            if run.get("interrupted"):
                click.echo("Run:       interrupted")
            if run.get("wait_interrupted"):
                click.echo("Run:       stopped waiting for the closing readings")
    except OSError:
        # After a SIGHUP the terminal may be gone: the exit status still
        # tells how the run ended.
        pass
    import signal

    if signal.SIGINT in quiet:
        _restore_signal_handlers({signal.SIGINT: quiet[signal.SIGINT]})
    if exit_status:
        sys.exit(exit_status)


@main.command("power-all")
@override_claim_option
@click.argument("action", type=click.Choice(["on", "off"]))
@click.option("--project", "-p", help="Filter by project name")
@click.option("--yes", "-y", is_flag=True, help=_YES_REQUIRED_HELP)
@click.pass_context
def power_all_cmd(
    ctx: click.Context,
    action: str,
    project: str | None,
    yes: bool,
    override_claim: bool,
) -> None:
    """Turn power on or off for all SBCs.

    Boards another user has claimed (or that share a plug, SDWire, console
    or relay with one) are skipped, unless --override-claim. Power-on sets
    each board's pre_power relays first. Asks for confirmation on a
    terminal; without one it needs --yes.
    """
    from labctl.actuators.runtime import (
        ClaimLostDuringWait,
        OutletWait,
        power_off_board,
        power_on_with_bindings,
    )

    manager = _get_manager(ctx)

    sbcs = manager.list_sbcs(project=project)
    sbcs_with_plugs = [s for s in sbcs if s.power_plug is not None]

    if not sbcs_with_plugs:
        filter_msg = f" in project '{project}'" if project else ""
        click.echo(f"No SBCs with power plugs assigned{filter_msg}.")
        return

    claimed = {}
    for sbc in sbcs_with_plugs:
        claims = _all_conflicts(ctx, sbc.name)
        if claims:
            claimed[sbc.name] = claims
    if override_claim:  # the listing names them
        ctx.obj.setdefault("announced_claims", set()).update(
            c.id for claims in claimed.values() for c in claims
        )

    # Show what will be affected
    click.echo(f"SBCs to power {action.upper()}:")
    for sbc in sbcs_with_plugs:
        plug_info = f"{sbc.power_plug.plug_type.value} @ {sbc.power_plug.address}"
        note = ""
        if sbc.name in claimed:
            holders = ", ".join(
                f"'{_holder(c)}'"
                + ("" if c.sbc_name == sbc.name else f" on '{c.sbc_name}'")
                for c in claimed[sbc.name]
            )
            verb = "overriding" if override_claim else "skipped:"
            note = f" [{verb} claimed by {holders}]"
        click.echo(f"  - {sbc.name} ({plug_info}){note}")

    targets = [s for s in sbcs_with_plugs if override_claim or s.name not in claimed]

    def record_skipped():  # each skipped board is a refusal (#60)
        for name, found in claimed.items():
            _record_cli_refusal(name, found[0])

    if not targets:
        record_skipped()
        click.echo("\nNothing to do: every board is claimed by another user.")
        sys.exit(1)

    _confirm_or_require_yes(
        yes,
        f"\nPower {action.upper()} {len(targets)} SBC(s)?",
        f"powers {action} {len(targets)} SBC(s)",
    )
    if not override_claim:
        record_skipped()

    # Execute power commands
    success_count = 0
    skipped = len(sbcs_with_plugs) - len(targets)
    overridden: set[int] = set()
    for i, sbc in enumerate(targets):
        # Re-check (claims may have appeared since the listing). Boards
        # sharing a plug reach the same claims: record each override once.
        conflicts = _all_conflicts(ctx, sbc.name)
        if not conflicts:
            # Heartbeats the user's own claim; catches one made just now.
            late = _cli_claim_conflict(ctx, sbc.name)
            if late is not None:
                conflicts = _all_conflicts(ctx, sbc.name) or [late]
        if conflicts and not override_claim:
            _record_cli_refusal(sbc.name, conflicts[0])
            click.echo(
                f"  {sbc.name}: SKIPPED - claimed by '{_holder(conflicts[0])}'",
                err=True,
            )
            skipped += 1
            continue
        _announce_override(conflicts, "Overriding")  # any not listed above
        for claim in conflicts:
            if claim.id not in overridden:
                overridden.add(claim.id)
                # Logs the override on that board (no sharers, no heartbeat).
                _cli_claim_conflict(ctx, claim.sbc_name, override=True, direct=False)
        try:
            controller = PowerController.from_plug(sbc.power_plug)
            # Boards still to come are switched (and recorded) in their own
            # turn; others on the outlet are recorded here.
            later = {t.name for t in targets[i + 1 :]}
            wait = OutletWait()
            if action == "on":
                result = power_on_with_bindings(
                    manager,
                    sbc,
                    controller,
                    skip_sharers=later,
                    wait=wait,
                    on_wait=_echo_outlet_wait,
                    after_wait=_claim_still_free(ctx, sbc.name, override_claim),
                )
            else:
                result = power_off_board(manager, sbc, controller, skip_sharers=later)

            if result:
                note = wait.note()
                click.echo(
                    f"  {sbc.name}: {action.upper()} OK"
                    + (f" ({note})" if note else "")
                )
                success_count += 1
            else:
                click.echo(f"  {sbc.name}: FAILED", err=True)
        except ClaimLostDuringWait as e:
            # Claimed while this power-on waited out its cycle delay.
            _record_cli_refusal(sbc.name, e.refusal)
            click.echo(
                f"  {sbc.name}: SKIPPED - claimed by '{_holder(e.refusal)}' "
                "while it waited out its cycle delay",
                err=True,
            )
            skipped += 1
        except Exception as e:
            click.echo(f"  {sbc.name}: ERROR - {e}", err=True)

    summary = f"\n{success_count}/{len(sbcs_with_plugs)} SBCs powered {action.upper()}"
    if skipped:
        summary += f" ({skipped} skipped: claimed by another user)"
    click.echo(summary)


# --- Actuator Commands ---


def _channel_state_choice():
    return click.Choice(["open", "closed"])


def _shape_mode_choice():
    return click.Choice(["latch", "momentary"])


def _sample_phase_choice():
    # post-power isn't offered: nothing acts on it (the manager refuses it).
    return click.Choice(["pre-power", "none"])


def _normalize_phase(value: str):
    """Map the dashed CLI value to the underscored enum value."""
    from labctl.core.models import SamplePhase

    return SamplePhase(value.replace("-", "_"))


def _build_transport_for(actuator):
    """Construct a Transport from an actuator row's transport hints."""
    from labctl.actuators import Transport

    return Transport(
        device_path=actuator.device_path,
        vid=actuator.vid,
        pid=actuator.pid,
        serial_no=actuator.serial_no,
    )


@main.group("actuator")
def actuator_group() -> None:
    """Manage USB relays and similar actuators."""


@actuator_group.command("add")
@click.argument("name")
@click.option(
    "--driver",
    type=click.Choice([d.value for d in DriverName]),
    required=True,
    help=(
        "Driver implementation to use. Only lcus1_serial is implemented "
        "(needs the actuators extra); the others are refused."
    ),
)
@click.option(
    "--device",
    "device_path",
    type=str,
    default=None,
    help="Device path (e.g. /dev/lab/relay-rack1-a).",
)
@click.option("--vid", default=None, help="USB vendor id (hex).")
@click.option("--pid", default=None, help="USB product id (hex).")
@click.option("--serial", "serial_no", default=None, help="USB serial number.")
@click.option(
    "--channels",
    type=int,
    default=1,
    show_default=True,
    help=(
        "Number of channels on the device. Required for non-enumerable "
        "drivers (LCUS-1). For drivers that enumerate, this is a hint "
        "and a mismatch is reported."
    ),
)
@click.pass_context
def actuator_add_cmd(
    ctx: click.Context,
    name: str,
    driver: str,
    device_path: str | None,
    vid: str | None,
    pid: str | None,
    serial_no: str | None,
    channels: int,
) -> None:
    """Register a new actuator and create its channels."""
    from labctl.actuators import get_driver
    from labctl.core.models import ChannelState, DriverName

    if channels < 1:
        raise click.UsageError("--channels must be at least 1")

    driver_name = DriverName(driver)

    # Validate the driver is available before writing any rows so a
    # bad provisioning command doesn't leave half-state behind.
    try:
        probe_driver = get_driver(driver_name, expected_channel_count=channels)
    except NotImplementedError as e:
        raise click.UsageError(str(e))

    enumerated = probe_driver.channel_count()
    if enumerated is not None and enumerated != channels:
        raise click.UsageError(
            f"driver enumerated {enumerated} channels but --channels={channels} "
            f"disagrees; pass --channels {enumerated}"
        )

    manager = _get_manager(ctx)
    actuator = manager.create_actuator(
        name,
        driver_name,
        device_path=device_path,
        vid=vid,
        pid=pid,
        serial_no=serial_no,
    )
    for i in range(1, channels + 1):
        manager.add_actuator_channel(actuator.id, i, default_state=ChannelState.OPEN)
    click.echo(f"Added actuator {name!r} ({driver}, {channels} channel(s))")


@actuator_group.command("list")
@click.pass_context
def actuator_list_cmd(ctx: click.Context) -> None:
    """List provisioned actuators."""
    manager = _get_manager(ctx)
    actuators = manager.list_actuators()
    if not actuators:
        click.echo("No actuators configured.")
        return

    click.echo(f"{'NAME':<24} {'DRIVER':<14} {'CH':<3} {'DEVICE':<28} {'PROBE'}")
    click.echo("-" * 80)
    for a in actuators:
        device = a.device_path or "-"
        probe = a.last_probe_result or "-"
        click.echo(
            f"{a.name:<24} {a.driver.value:<14} {len(a.channels):<3} "
            f"{device:<28} {probe}"
        )


@actuator_group.command("probe")
@click.argument("name")
@click.pass_context
def actuator_probe_cmd(ctx: click.Context, name: str) -> None:
    """Probe an actuator for reachability (read-only)."""
    from labctl.actuators import get_driver

    manager = _get_manager(ctx)
    actuator = manager.get_actuator_by_name(name)
    if not actuator:
        click.echo(f"Error: actuator {name!r} not found", err=True)
        sys.exit(1)

    try:
        driver = get_driver(
            actuator.driver, expected_channel_count=len(actuator.channels)
        )
    except NotImplementedError as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)

    transport = _build_transport_for(actuator)
    # Probe path: open + close transient. The driver guarantees no
    # channel state is touched.
    try:
        driver.open(transport)
        outcome = driver.probe()
    except Exception as e:  # noqa: BLE001
        click.echo(f"Error: probe failed: {e}", err=True)
        manager.record_actuator_probe(actuator.id, "error")
        sys.exit(1)
    finally:
        driver.close()

    manager.record_actuator_probe(actuator.id, outcome.result.value)

    if outcome.detail:
        click.echo(f"Probe: {outcome.result.value} ({outcome.detail})")
    else:
        click.echo(f"Probe: {outcome.result.value}")
    if outcome.result.value != "ok":
        sys.exit(1)


def _actuator_set_claim_check(ctx, kwargs, override, probe):
    """Driving a channel acts on every board bound to it, or to the same
    channel of another record for that relay board."""
    manager = _get_manager(ctx)
    actuator = manager.get_actuator_by_name(kwargs["name"])
    ch = actuator and manager.get_actuator_channel(actuator.id, kwargs["channel"])
    if not ch:
        return []  # the command reports it
    return _check_bound_claims_cli(ctx, {ch.id}, override, probe=probe)


@actuator_group.command("set")
@destructive_command("Drive a relay channel directly")
@claim_checked(check=_actuator_set_claim_check)
@click.argument("name")
@click.argument("channel", type=int)
@click.argument("state", type=_channel_state_choice())
@click.pass_context
def actuator_set_cmd(ctx: click.Context, name: str, channel: int, state: str) -> None:
    """Drive a channel directly (bypasses bindings).

    Provisioning aid for verifying wiring; production paths should go
    through `labctl bindings actuate / release / press`. CHANNEL is 1-based.
    """
    from labctl.actuators import DriverError, get_driver
    from labctl.core.models import ChannelState

    manager = _get_manager(ctx)
    actuator = manager.get_actuator_by_name(name)
    if not actuator:
        click.echo(f"Error: actuator {name!r} not found", err=True)
        sys.exit(1)

    ch = manager.get_actuator_channel(actuator.id, channel)
    if not ch:
        click.echo(f"Error: channel {channel} not on {name!r}", err=True)
        sys.exit(1)

    target_state = ChannelState(state)

    try:
        driver = get_driver(
            actuator.driver, expected_channel_count=len(actuator.channels)
        )
    except NotImplementedError as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)

    from labctl.actuators.runtime import _audit_raw_actuator_set, drive_raw

    transport = _build_transport_for(actuator)
    try:
        outcome = drive_raw(manager, driver, transport, actuator, ch, target_state)
    except DriverError as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)

    if outcome.value != "ok":
        _audit_raw_actuator_set(
            manager,
            actuator,
            ch,
            target_state,
            ok=False,
            error=outcome.value,
        )
        click.echo(f"Error: set_channel returned {outcome.value}", err=True)
        sys.exit(1)

    manager.update_channel_state(ch.id, target_state)
    _audit_raw_actuator_set(
        manager,
        actuator,
        ch,
        target_state,
        ok=True,
    )
    click.echo(f"Set {name}[{channel}] -> {state}")


@actuator_group.command("remove")
@override_claim_option
@click.argument("name")
@click.option("--yes", "-y", is_flag=True, help=_YES_REQUIRED_HELP)
@click.pass_context
def actuator_remove_cmd(
    ctx: click.Context, name: str, yes: bool, override_claim: bool
) -> None:
    """Remove an actuator and any bindings that reference it."""
    manager = _get_manager(ctx)
    actuator = manager.get_actuator_by_name(name)
    if not actuator:
        click.echo(f"Error: actuator {name!r} not found", err=True)
        sys.exit(1)

    # Deleting the record drops its bindings, not the other records for
    # the same relay board, so only boards bound to its own channels count.
    channel_ids = {ch.id for ch in actuator.channels}
    _announce_override(
        _check_bound_claims_cli(
            ctx, channel_ids, override_claim, same_device=False, probe=True
        )
    )
    _confirm_or_require_yes(
        yes,
        f"Remove actuator {name!r} and any bindings on its channels?",
        f"removes actuator {name!r}",
    )
    _check_bound_claims_cli(ctx, channel_ids, override_claim, same_device=False)

    manager.delete_actuator(actuator.id)
    click.echo(f"Removed actuator {name!r}")


# --- Binding Commands ---


@main.command("bind")
@override_claim_option
@click.argument("sbc_name")
@click.argument("purpose")
@click.option("--actuator", "actuator_name", required=True, help="Actuator name.")
@click.option("--channel", type=int, required=True, help="Channel index (1-based).")
@click.option(
    "--mode",
    type=_shape_mode_choice(),
    required=True,
    help="latch (sustained) or momentary (pulsed).",
)
@click.option(
    "--active-when",
    type=_channel_state_choice(),
    default="closed",
    show_default=True,
    help=(
        "Which physical state means 'asserted' for this binding. Must "
        "differ from the channel's default state (open for new actuators)."
    ),
)
@click.option(
    "--pulse-ms",
    type=int,
    default=None,
    help="Pulse duration in ms (required when --mode=momentary).",
)
@click.option(
    "--phase",
    "sample_phase",
    type=_sample_phase_choice(),
    default="none",
    show_default=True,
    help=(
        "When the binding's value matters: pre-power straps "
        "(recovery_mode, boot_select) are set before every power-on; "
        "none. (post-power isn't implemented yet.)"
    ),
)
@click.option(
    "--notes",
    default=None,
    help="Free-text notes (wiring photo URL, polarity, etc.).",
)
@click.pass_context
def bind_cmd(
    ctx: click.Context,
    sbc_name: str,
    purpose: str,
    actuator_name: str,
    channel: int,
    mode: str,
    active_when: str,
    pulse_ms: int | None,
    sample_phase: str,
    notes: str | None,
    override_claim: bool,
) -> None:
    """Bind an actuator channel to a (target SBC, purpose) pair."""
    from labctl.core.models import ChannelState, ShapeMode

    manager = _get_manager(ctx)
    sbc = manager.get_sbc_by_name(sbc_name)
    if not sbc:
        click.echo(f"Error: SBC {sbc_name!r} not found", err=True)
        sys.exit(1)
    actuator = manager.get_actuator_by_name(actuator_name)
    if not actuator:
        click.echo(f"Error: actuator {actuator_name!r} not found", err=True)
        sys.exit(1)
    ch = manager.get_actuator_channel(actuator.id, channel)
    if not ch:
        click.echo(
            f"Error: channel {channel} not on {actuator_name!r}",
            err=True,
        )
        sys.exit(1)

    shape_mode = ShapeMode(mode)
    shape_active = ChannelState(active_when)

    if shape_mode is ShapeMode.MOMENTARY and pulse_ms is None:
        raise click.UsageError("--pulse-ms is required when --mode=momentary")
    if shape_mode is ShapeMode.LATCH and pulse_ms is not None:
        raise click.UsageError("--pulse-ms only applies to momentary bindings")

    # Wiring-polarity validation: if default_state == active, the device
    # would always boot asserted — almost always a wiring mistake.
    # See SPEC_actuators.md §"Wiring polarity validation".
    if ch.default_state == shape_active:
        raise click.UsageError(
            f"binding has default_state={ch.default_state.value} and "
            f"active={shape_active.value}; the device would always be "
            f"asserted. Verify wiring or pass "
            f"--active-when {'open' if shape_active.value == 'closed' else 'closed'}."
        )

    # A channel takes one binding; if a claimed board has it (or another
    # channel of the same relay board), say so rather than "already bound".
    _check_bound_claims_cli(ctx, {ch.id}, override_claim, for_sbc=sbc_name)
    _check_claim_cli(ctx, sbc_name, override_claim, shared=False)

    try:
        binding = manager.create_binding(
            sbc.id,
            purpose,
            ch.id,
            shape_mode=shape_mode,
            shape_active=shape_active,
            momentary_pulse_ms=pulse_ms,
            sample_phase=_normalize_phase(sample_phase),
            notes=notes,
        )
    except ValueError as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)
    click.echo(
        f"Bound {sbc.name}:{purpose} -> {actuator.name}[{channel}] "
        f"({mode}, active={active_when}, phase={sample_phase})"
    )
    _ = binding  # silence linter; created for side effects + audit


@main.command("unbind")
@destructive_command("Remove the binding")
@claim_checked(shared=False)
@click.argument("sbc_name")
@click.argument("purpose")
@click.pass_context
def unbind_cmd(ctx: click.Context, sbc_name: str, purpose: str) -> None:
    """Remove a binding."""
    manager = _get_manager(ctx)
    sbc = manager.get_sbc_by_name(sbc_name)
    if not sbc:
        click.echo(f"Error: SBC {sbc_name!r} not found", err=True)
        sys.exit(1)
    binding = manager.get_binding_by_target(sbc.id, purpose)
    if not binding:
        click.echo(f"Error: no binding for {sbc_name}:{purpose}", err=True)
        sys.exit(1)
    manager.delete_binding(binding.id)
    click.echo(f"Unbound {sbc_name}:{purpose}")


@main.group("bindings")
def bindings_group() -> None:
    """Inspect and drive actuator bindings."""


def _channel_busy_error():
    """Lazy import of ChannelBusyError so the actuators module load lands
    only when the claim path actually needs it."""
    from labctl.actuators.runtime import ChannelBusyError

    return ChannelBusyError


def _resolve_binding_for_verb(ctx, sbc_name: str, purpose: str):
    """Look up the binding for ``(sbc_name, purpose)`` or exit non-zero."""
    manager = _get_manager(ctx)
    sbc = manager.get_sbc_by_name(sbc_name)
    if not sbc:
        click.echo(f"Error: SBC {sbc_name!r} not found", err=True)
        sys.exit(1)
    binding = manager.get_binding_by_target(sbc.id, purpose)
    if not binding:
        click.echo(f"Error: no binding for {sbc_name}:{purpose}", err=True)
        sys.exit(1)
    return manager, binding


def _run_actuator_verb(ctx, sbc_name: str, purpose: str, fn):
    """Common error-handling wrapper for actuate/release/press."""
    from labctl.actuators.runtime import (
        ActuationError,
        BindingShapeError,
        ChannelBusyError,
    )

    manager, binding = _resolve_binding_for_verb(ctx, sbc_name, purpose)
    try:
        fn(manager, binding)
    except BindingShapeError as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(2)
    except ChannelBusyError as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(3)
    except ActuationError as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)


@bindings_group.command("actuate")
@destructive_command("Assert the binding")
@claim_checked()
@click.argument("sbc_name")
@click.argument("purpose")
@click.pass_context
def bindings_actuate_cmd(ctx: click.Context, sbc_name: str, purpose: str) -> None:
    """Drive a latch binding to its active state (sets desired=asserted)."""
    from labctl.actuators.runtime import actuate_binding

    _run_actuator_verb(ctx, sbc_name, purpose, actuate_binding)
    click.echo(f"Actuated {sbc_name}:{purpose}")


@bindings_group.command("release")
@destructive_command("Release the binding")
@claim_checked()
@click.argument("sbc_name")
@click.argument("purpose")
@click.pass_context
def bindings_release_cmd(ctx: click.Context, sbc_name: str, purpose: str) -> None:
    """Drive a latch binding away from active (sets desired=released)."""
    from labctl.actuators.runtime import release_binding

    _run_actuator_verb(ctx, sbc_name, purpose, release_binding)
    click.echo(f"Released {sbc_name}:{purpose}")


@bindings_group.command("press")
@destructive_command("Pulse the binding")
@claim_checked()
@click.argument("sbc_name")
@click.argument("purpose")
@click.pass_context
def bindings_press_cmd(ctx: click.Context, sbc_name: str, purpose: str) -> None:
    """Pulse a momentary binding for its configured pulse_ms."""
    from labctl.actuators.runtime import press_binding

    _run_actuator_verb(ctx, sbc_name, purpose, press_binding)
    click.echo(f"Pressed {sbc_name}:{purpose}")


def _run_composite(ctx, sbc_name: str, fn_name: str, fn) -> None:
    """Wrap a composite (enter_recovery / exit_recovery) with shared setup."""
    from labctl.actuators.runtime import ActuationError

    manager = _get_manager(ctx)
    sbc = manager.get_sbc_by_name(sbc_name)
    if not sbc:
        click.echo(f"Error: SBC {sbc_name!r} not found", err=True)
        sys.exit(1)
    if not sbc.power_plug:
        click.echo(f"Error: {sbc_name!r} has no power plug configured", err=True)
        sys.exit(1)

    controller, _sbc = _get_power_controller(manager, sbc_name)
    try:
        delay, _warning = _resolve_cycle_delay(manager, sbc, None)
    except ValueError as e:  # an out-of-range stored delay; nothing touched
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)

    try:
        fn(manager, sbc, controller, delay_s=delay)
    except ActuationError as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)
    except RuntimeError as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)


@main.command("enter-recovery")
@destructive_command("Enter recovery (power off, assert strap, power on)")
@claim_checked()
@click.argument("sbc_name")
@click.pass_context
def enter_recovery_cmd(ctx: click.Context, sbc_name: str) -> None:
    """Power-aware "enter recovery mode" composite.

    Needs a binding with purpose `recovery_mode` (see `labctl bind`).

    \b
    Sequence:
      1. Probe the recovery_mode actuator and check the pre_power relays
         (read-only; abort before switching anything if one fails).
      2. power_off
      3. sleep: the largest stored cycle delay (`edit --cycle-delay`)
         among the boards on the SBC's plug outlet, a board without one
         counting as 3 s
      4. Engage the recovery_mode strap (desired=asserted).
      5. Set the pre_power relays, then power_on.
    """
    from labctl.actuators.runtime import enter_recovery

    _run_composite(ctx, sbc_name, "enter_recovery", enter_recovery)
    click.echo(f"Entered recovery: {sbc_name}")


@main.command("exit-recovery")
@destructive_command("Exit recovery (power cycle without the strap)")
@claim_checked()
@click.argument("sbc_name")
@click.pass_context
def exit_recovery_cmd(ctx: click.Context, sbc_name: str) -> None:
    """Power-aware "leave recovery mode" composite (release strap, normal boot).

    Needs a binding with purpose `recovery_mode`. Same sequence as
    enter-recovery, but releases the strap (desired=released).
    """
    from labctl.actuators.runtime import exit_recovery

    _run_composite(ctx, sbc_name, "exit_recovery", exit_recovery)
    click.echo(f"Exited recovery: {sbc_name}")


@bindings_group.command("status")
@click.argument("sbc_name")
@click.argument("purpose")
@click.pass_context
def bindings_status_cmd(ctx: click.Context, sbc_name: str, purpose: str) -> None:
    """Show a binding's desired and last-known state (read-only)."""
    from labctl.actuators.runtime import binding_status

    manager, binding = _resolve_binding_for_verb(ctx, sbc_name, purpose)
    info = binding_status(manager, binding)

    click.echo(f"Binding:    {info['binding']['sbc']}:{info['binding']['purpose']}")
    click.echo(
        f"Actuator:   {info['actuator']['name']}[{info['channel']['index']}]"
        f"  ({info['actuator']['driver']})"
    )
    note = info["binding"].get("sample_phase_note")
    click.echo(
        f"Shape:      {info['binding']['shape_mode']}, "
        f"active={info['binding']['shape_active']}, "
        f"phase={info['binding']['sample_phase']}" + (f" ({note})" if note else "")
    )
    click.echo(f"Desired:    {info['binding']['desired_state']}")
    last = info["channel"]["last_state"] or "unknown"
    changed = info["channel"]["last_changed_at"]
    when = timeutil.db_local(changed) if changed else "never"
    click.echo(
        f"Last:       {last} (changed {when}, "
        f"{info['channel']['cycle_count']} cycle(s))"
    )


@bindings_group.command("list")
@click.option("--target", "target_sbc", default=None, help="Filter to one SBC.")
@click.pass_context
def bindings_list_cmd(ctx: click.Context, target_sbc: str | None) -> None:
    """List bindings (optionally filtered by target SBC).

    post_power bindings (stored by earlier versions) are marked * as
    inactive: nothing acts on them.
    """
    from labctl.core.models import SamplePhase

    manager = _get_manager(ctx)
    sbc_id = None
    if target_sbc:
        sbc = manager.get_sbc_by_name(target_sbc)
        if not sbc:
            click.echo(f"Error: SBC {target_sbc!r} not found", err=True)
            sys.exit(1)
        sbc_id = sbc.id

    bindings = manager.list_bindings(sbc_id=sbc_id)
    if not bindings:
        click.echo("No bindings configured.")
        return

    click.echo(
        f"{'TARGET':<18} {'PURPOSE':<16} {'ACTUATOR':<22} "
        f"{'CH':<3} {'MODE':<10} {'ACTIVE':<7} {'PHASE':<11} DESIRED"
    )
    click.echo("-" * 100)
    inactive = False
    for b in bindings:
        phase = b.sample_phase.value
        if b.sample_phase is SamplePhase.POST_POWER:
            phase += "*"
            inactive = True
        click.echo(
            f"{(b.sbc_name or '?'):<18} {b.purpose:<16} "
            f"{(b.actuator_name or '?'):<22} {(b.channel_index or 0):<3} "
            f"{b.shape_mode.value:<10} {b.shape_active.value:<7} "
            f"{phase:<11} {b.desired_state.value}"
        )
    if inactive:
        click.echo(
            "\n* post_power isn't implemented yet: these bindings are never "
            "applied around power-on."
        )


# --- Console and SSH Commands ---


@main.command("log")
@click.argument("sbc_name")
@click.option(
    "--type",
    "-t",
    "port_type",
    type=click.Choice([t.value for t in PortType]),
    default="console",
    help="Port type (default: console)",
)
@click.option(
    "--output",
    "-o",
    type=click.Path(path_type=Path),
    help="Output log file (default: <sbc>-<timestamp>.log)",
)
@click.option(
    "--follow",
    "-f",
    is_flag=True,
    help="Also echo each logged line to the terminal",
)
@click.option(
    "--lines",
    "-n",
    type=int,
    help="Capture N lines then exit",
)
@click.option(
    "--timestamp/--no-timestamp",
    default=True,
    help="Add timestamps to output (default: on)",
)
@click.pass_context
def log_cmd(
    ctx: click.Context,
    sbc_name: str,
    port_type: str,
    output: Path | None,
    follow: bool,
    lines: int | None,
    timestamp: bool,
) -> None:
    """Capture serial output to a log file.

    Connects to an SBC's serial port and logs all output to a file until
    Ctrl+C (or until --lines are captured), reconnecting if the connection
    drops. By default, creates a timestamped log file in the current
    directory.

    \b
    Examples:
      labctl log pi4                     # Log to pi4-<timestamp>.log
      labctl log pi4 -o serial.log       # Log to specific file
      labctl log pi4 -f                  # Also echo lines to the terminal
      labctl log pi4 -n 100              # Capture 100 lines then exit
    """
    import select
    import socket
    from datetime import datetime

    manager = _get_manager(ctx)

    sbc = manager.get_sbc_by_name(sbc_name)
    if not sbc:
        click.echo(f"Error: SBC '{sbc_name}' not found", err=True)
        sys.exit(1)

    # Find the requested port type
    target_type = PortType(port_type)
    port = None
    for p in sbc.serial_ports:
        if p.port_type == target_type:
            port = p
            break

    if not port:
        click.echo(f"Error: No {port_type} port assigned to '{sbc_name}'", err=True)
        sys.exit(1)

    if not port.tcp_port:
        click.echo("Error: Port has no TCP port configured for logging", err=True)
        sys.exit(1)

    # Determine output file
    if output is None:
        ts = datetime.now().strftime("%Y%m%d-%H%M%S")
        output = Path(f"{sbc_name}-{ts}.log")

    click.echo(f"Logging {sbc_name} to {output}")
    if lines:
        click.echo(f"Will capture {lines} lines then exit")
    else:
        click.echo("Press Ctrl+C to stop")

    line_count = 0
    reconnect_delay = 2

    try:
        with open(output, "a") as f:
            while True:
                sock = None
                try:
                    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                    sock.connect(("localhost", port.tcp_port))
                    sock.setblocking(False)

                    if follow:
                        click.echo(f"Connected to localhost:{port.tcp_port}")

                    buffer = b""

                    while True:
                        readable, _, _ = select.select([sock], [], [], 1.0)
                        if readable:
                            try:
                                data = sock.recv(4096)
                                if not data:
                                    # Connection closed — break to reconnect
                                    break

                                buffer += data

                                while b"\n" in buffer:
                                    line, buffer = buffer.split(b"\n", 1)
                                    try:
                                        line_str = line.decode(
                                            "utf-8", errors="replace"
                                        ).rstrip()
                                    except Exception:
                                        line_str = line.decode("latin-1").rstrip()

                                    if timestamp:
                                        ts_str = datetime.now().strftime(
                                            "%Y-%m-%d %H:%M:%S.%f"
                                        )[:-3]
                                        log_line = f"[{ts_str}] {line_str}\n"
                                    else:
                                        log_line = f"{line_str}\n"

                                    f.write(log_line)
                                    f.flush()

                                    if follow:
                                        click.echo(log_line, nl=False)

                                    line_count += 1

                                    if lines and line_count >= lines:
                                        click.echo(f"\nCaptured {line_count} lines")
                                        return

                            except BlockingIOError:
                                pass

                except (ConnectionRefusedError, OSError):
                    pass
                finally:
                    if sock:
                        try:
                            sock.close()
                        except Exception:
                            pass

                # Reconnect after disconnect or connection failure
                if lines and line_count >= lines:
                    return

                if follow:
                    click.echo(f"Disconnected. Reconnecting in {reconnect_delay}s...")

                import time

                time.sleep(reconnect_delay)

    except KeyboardInterrupt:
        click.echo(f"\nLogged {line_count} lines to {output}")


@main.command("console")
@click.argument("sbc_name")
@click.option(
    "--type",
    "-t",
    "port_type",
    type=click.Choice([t.value for t in PortType]),
    default="console",
    help="Port type (default: console)",
)
@click.pass_context
def console_cmd(ctx: click.Context, sbc_name: str, port_type: str) -> None:
    """Connect to an SBC's serial console.

    Looks up the SBC by name and connects to its configured serial port.
    """
    manager = _get_manager(ctx)
    config: Config = ctx.obj["config"]

    sbc = manager.get_sbc_by_name(sbc_name)
    if not sbc:
        click.echo(f"Error: SBC '{sbc_name}' not found", err=True)
        sys.exit(1)

    # Find the requested port type
    target_type = PortType(port_type)
    port = None
    for p in sbc.serial_ports:
        if p.port_type == target_type:
            port = p
            break

    if not port:
        click.echo(f"Error: No {port_type} port assigned to '{sbc_name}'", err=True)
        click.echo("Use 'labctl port assign' to assign a serial port first.")
        sys.exit(1)

    # Connect via TCP if available
    if port.tcp_port and config.ser2net.enabled:
        blocked = _find_proxy_blocking_sbc(manager, config, port=port)
        if blocked:
            _refuse_when_proxy_active(blocked[0], blocked[1], "console")
        _connect_tcp("localhost", port.tcp_port)
    else:
        blocked = _find_proxy_blocking_sbc(manager, config, port=port)
        if blocked:
            _refuse_when_proxy_active(blocked[0], blocked[1], "console")
        _connect_direct(Path(port.device_path), port.baud_rate)


@main.command("ssh")
@click.argument("sbc_name")
@click.option("--user", "-u", help="SSH username (overrides SBC default)")
@click.pass_context
def ssh_cmd(ctx: click.Context, sbc_name: str, user: str | None) -> None:
    """SSH to an SBC.

    Looks up the SBC by name and connects via SSH using its configured IP address.
    """
    manager = _get_manager(ctx)

    sbc = manager.get_sbc_by_name(sbc_name)
    if not sbc:
        click.echo(f"Error: SBC '{sbc_name}' not found", err=True)
        sys.exit(1)

    ip = sbc.primary_ip
    if not ip:
        click.echo(f"Error: No IP address configured for '{sbc_name}'", err=True)
        click.echo("Use 'labctl network set' to configure an IP address first.")
        sys.exit(1)

    ssh_user = user or sbc.ssh_user
    click.echo(f"Connecting to {sbc_name} ({ssh_user}@{ip})...")

    try:
        subprocess.run(["ssh", f"{ssh_user}@{ip}"], check=False)
    except FileNotFoundError:
        click.echo("Error: 'ssh' command not found", err=True)
        sys.exit(1)


# --- Status Commands ---


@main.command("status")
@click.option("--project", "-p", help="Filter by project name")
@click.option(
    "--watch",
    "-w",
    is_flag=True,
    help="Continuously update status display",
)
@click.option(
    "--interval",
    "-i",
    type=int,
    default=5,
    help="Watch interval in seconds (default: 5)",
)
@click.option(
    "--fast",
    "-f",
    is_flag=True,
    help=(
        "Skip live power probes; show the cached value written by the "
        "monitor daemon. Renders instantly even if a power plug is slow "
        "or unreachable. Stale readings (older than 2 minutes, or twice "
        "health.power_check_interval if longer) are dimmed."
    ),
)
@click.pass_context
def status_cmd(
    ctx: click.Context,
    project: str | None,
    watch: bool,
    interval: int,
    fast: bool,
) -> None:
    """Show status overview of all SBCs.

    \b
    Examples:
      labctl status              # Show status once
      labctl status -w           # Watch mode (updates every 5s)
      labctl status -w -i 10     # Watch mode with 10s interval
    """

    def display_status():
        manager = _get_manager(ctx)
        sbcs = manager.list_sbcs(project=project)

        if not sbcs:
            filter_msg = f" in project '{project}'" if project else ""
            click.echo(f"No SBCs configured{filter_msg}.")
            return False

        # Status colors (ANSI)
        colors = {
            Status.ONLINE: "\033[32m",  # Green
            Status.OFFLINE: "\033[31m",  # Red
            Status.BOOTING: "\033[33m",  # Yellow
            Status.ERROR: "\033[31m",  # Red
            Status.UNKNOWN: "\033[90m",  # Gray
        }
        reset = "\033[0m"

        # Index active claims by sbc_name for O(1) per-row lookup.
        claims_by_sbc = {c.sbc_name: c for c in manager.list_active_claims()}
        if fast:
            stale = _status_fast_stale_threshold(ctx.obj["config"])
            power_by_sbc = _cached_status_power_states(sbcs, reset, stale)
        else:
            power_by_sbc = _collect_status_power_states(sbcs, reset)

        click.echo(
            f"{'NAME':<15} {'PROJECT':<12} {'STATUS':<12} {'IP':<15} "
            f"{'POWER':<6} {'CLAIM':<30}"
        )
        click.echo("-" * 90)

        for sbc in sbcs:
            color = colors.get(sbc.status, "")
            status_str = f"{color}{sbc.status.value:<12}{reset}"
            ip = sbc.primary_ip or "-"
            project_name = sbc.project or "-"
            power = power_by_sbc.get(sbc.name, "-")

            claim = claims_by_sbc.get(sbc.name)
            if claim is None:
                claim_str = "-"
            else:
                remaining = (
                    int(claim.time_remaining.total_seconds())
                    if claim.time_remaining is not None
                    else None
                )
                marker = " ⚠" if claim.pending_requests else ""
                held = "session" if claim.session_held else _format_remaining(remaining)
                claim_str = f"{claim.agent_name} ({held}){marker}"

            click.echo(
                f"{sbc.name:<15} {project_name:<12} {status_str} {ip:<15} "
                f"{power:<6} {claim_str:<30}"
            )

        _display_recent_activity(manager, limit=5)

        return True

    if watch:
        from datetime import datetime

        click.echo("Watching status (Ctrl+C to stop)...\n")
        try:
            while True:
                # Clear screen (ANSI escape)
                click.echo("\033[2J\033[H", nl=False)
                ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                click.echo(f"Lab Status (updated: {ts})\n")
                display_status()
                click.echo(f"\nRefreshing every {interval}s... (Ctrl+C to stop)")
                time.sleep(interval)
        except KeyboardInterrupt:
            click.echo("\nStopped watching")
    else:
        display_status()


# --- Claim Commands ---


def _cli_user() -> str:
    """The user a CLI invocation acts for: the login user, or under sudo
    the user who ran sudo (SUDO_USER), so a command that needs root (e.g.
    `sudo labctl serial udev --install`) keeps that user's claims, claim
    identity and activity-log name instead of becoming root. SUDO_USER
    counts only when the process really runs as root, as sudo sets it."""
    import getpass

    sudo_user = os.environ.get("SUDO_USER")
    if os.geteuid() == 0 and sudo_user and sudo_user != "root":
        return sudo_user
    return getpass.getuser()


def _cli_session_id() -> str:
    """CLI sessions are scoped to user@host (see _cli_user) so
    release-by-claimant works across invocations from the same user on the
    same machine, with or without sudo. Custody builds the same ID from an
    activity-log actor (ClaimActor.for_activity), so both use
    cli_session_id."""
    from labctl.core.models import cli_session_id

    return cli_session_id(_cli_user())


def _default_agent_name() -> str:
    return _cli_user()


def _refuse_claim_text(exc, nothing_done: str) -> NoReturn:
    """Exit for an InvalidClaimTextError, naming the option (#115), or the
    login name where the command takes no --name."""
    for param in click.get_current_context().command.params:
        if param.name == exc.field:
            raise click.BadParameter(
                f"{exc}. {nothing_done}", param_hint=f"'{param.opts[0]}'"
            )
    raise click.ClickException(f"your login name can't be used: {exc}. {nothing_done}")


def _parse_duration(raw: str) -> int:
    """Parse a duration string like '30m', '2h', or bare minutes into seconds."""
    s = raw.strip().lower()
    if not s:
        raise click.BadParameter("duration must not be empty")
    if s.endswith("h"):
        return int(float(s[:-1]) * 3600)
    if s.endswith("m"):
        return int(float(s[:-1]) * 60)
    if s.endswith("s"):
        return int(float(s[:-1]))
    # Bare integer = minutes (matches the spec's 30m/1h/4h phrasing).
    return int(float(s) * 60)


def _validate_duration(ctx: click.Context, seconds: int) -> int:
    """Apply ClaimsConfig min/max bounds; raise UsageError on violation."""
    config: Config = ctx.obj["config"]
    min_s = config.claims.min_duration_minutes * 60
    max_s = config.claims.max_duration_minutes * 60
    if seconds < min_s or seconds > max_s:
        raise click.UsageError(
            f"Duration {seconds}s is out of bounds "
            f"[{min_s}s, {max_s}s] (see claims.min/max_duration_minutes)"
        )
    return seconds


def _format_remaining(seconds: int | None) -> str:
    if seconds is None or seconds < 0:
        return "expired"
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m {seconds % 60}s"
    return f"{seconds // 3600}h {(seconds % 3600) // 60}m"


def _print_claim_row(claim) -> None:
    """Render one claim as a multi-line block on status-like output."""
    remaining_s = (
        int(claim.time_remaining.total_seconds())
        if claim.time_remaining is not None
        else None
    )
    expires_display = timeutil.local(claim.expires_at, "%H:%M:%S %Z")
    if claim.session_held:
        # Its session heartbeats it: the deadline is only how long it
        # outlives a silent session (#73).
        held = (
            f"held for its session; expires {expires_display} "
            "unless the session heartbeats it"
        )
    else:
        held = (
            f"expires {expires_display}, " f"remaining {_format_remaining(remaining_s)}"
        )
    click.echo(
        f"  {claim.sbc_name:<15} held by {claim.agent_name} "
        f"({claim.session_kind}, {held})"
    )
    if claim.reason:
        click.echo(f"      reason: {claim.reason}")
    if claim.renewal_count:
        click.echo(f"      renewed {claim.renewal_count}x")
    if claim.pending_requests:
        for req in claim.pending_requests:
            click.echo(f"      ⚠ release request from {req.requested_by}: {req.reason}")


def _refuse_own_claim(
    sbc_name: str,
    claim: Claim,
    *,
    manager: ResourceManager,
    config: Config,
    custody_id: str | None,
) -> None:
    """Exit 1: the caller already holds ``claim`` on ``sbc_name``.

    First the custody notice, as after a claim, for the caller's custody
    identity, by the rule MCP and REST follow
    (labctl.core.custody.custody_identity): the claim's own custody_id
    when the claim is this caller's (made from the CLI by the same user:
    the same claim session); else ``custody_id``; else ``cli:<user>``.
    The claim keeps its own custody_id; if the caller asked for another,
    a note says so."""
    from labctl.core.custody import custody_identity

    identity, note = custody_identity(
        claim, claim.session_id == _cli_session_id(), custody_id, _cli_custody_id()
    )
    _show_claim_custody(manager, config, sbc_name, identity)
    if note:
        click.echo(f"Note: {note}")
    remaining = (
        int(claim.time_remaining.total_seconds())
        if claim.time_remaining is not None
        else 0
    )
    click.echo(
        f"Error: you already hold the claim on '{sbc_name}' "
        f"({_format_remaining(remaining)} remaining). Extend it with "
        f"'labctl renew {sbc_name}'.",
        err=True,
    )
    sys.exit(1)


@main.command("claim")
@click.argument("sbc_name")
@click.option(
    "--duration",
    "-d",
    default=None,
    help=(
        "Duration like '90s', '30m', '2h', or minutes as integer (default: "
        "claims.default_duration_minutes; bounded by claims.min/"
        "max_duration_minutes)"
    ),
)
@click.option("--reason", "-r", required=True, help="Human-readable reason for audit")
@click.option(
    "--name", "-n", "agent_name", default=None, help="Agent identifier (default: $USER)"
)
@click.option(
    "--custody-id",
    default=None,
    help=(
        "Who you are for custody, at most 128 characters (default: "
        "cli:<user>). It grants no claim rights."
    ),
)
@click.option(
    "--acknowledge-nonfunctional",
    is_flag=True,
    help=(
        "Claim a board that requires an acknowledgement (labctl edit "
        "--custody-ack-required) although its last release said it is not "
        "functional. Recorded in the activity log; ignored where not "
        "needed."
    ),
)
@click.pass_context
def claim_cmd(
    ctx: click.Context,
    sbc_name: str,
    duration: str | None,
    reason: str,
    agent_name: str | None,
    custody_id: str | None,
    acknowledge_nonfunctional: bool,
) -> None:
    """Reserve an SBC for exclusive access.

    Then prints what labctl recorded about the board since your last
    claim on it ended (see 'labctl custody').

    A board can require an acknowledgement (labctl edit
    --custody-ack-required): after its last release said it is not
    functional, the claim is refused (exit 1) with who released it, when,
    what they said, and the custody notice, until you claim again with
    --acknowledge-nonfunctional.
    """
    from labctl.core.models import (
        ClaimConflict,
        InvalidClaimTextError,
        InvalidCustodyIdError,
        NonfunctionalUnacknowledgedError,
        UnknownSBCError,
        check_claim_text,
        validate_custody_id,
    )

    # Checked first: an invalid custody ID claims nothing.
    try:
        custody_id = validate_custody_id(custody_id)
    except InvalidCustodyIdError as exc:
        raise click.BadParameter(str(exc), param_hint="'--custody-id'")
    agent_name = agent_name or _default_agent_name()
    try:
        check_claim_text(reason=reason, agent_name=agent_name)
    except InvalidClaimTextError as exc:
        _refuse_claim_text(exc, "Nothing was claimed.")

    config: Config = ctx.obj["config"]
    manager = _get_manager(ctx)

    if duration is None:
        duration_seconds = config.claims.default_duration_minutes * 60
    else:
        duration_seconds = _parse_duration(duration)
    duration_seconds = _validate_duration(ctx, duration_seconds)

    # A board sharing hardware with one another user has claimed can't be
    # claimed: the claim would let this user drive the other's board. The
    # board's own holder comes first: that's the claim to ask about.
    actor = _cli_claim_actor()
    if config.claims.enabled:
        try:
            own = manager.get_open_claim(sbc_name)
        except UnknownSBCError:
            own = None  # claim_sbc reports it
        if own is not None and own.is_active and actor.holds(own):
            _refuse_own_claim(
                sbc_name, own, manager=manager, config=config, custody_id=custody_id
            )
        try:
            # An expired claim in its grace period still blocks everyone
            # but its holder from claiming this board (not from claiming
            # one sharing its hardware: see MCP_SERVER.md).
            held = manager.new_claim_conflict(
                sbc_name, actor, config.claims.grace_period_seconds
            )
        except UnknownSBCError:
            held = None
        if held is not None:
            _refuse_claimed(sbc_name, held, override_hint=False)

    try:
        claim = manager.claim_sbc(
            sbc_name=sbc_name,
            agent_name=agent_name,
            session_id=_cli_session_id(),
            session_kind="cli",
            duration_seconds=duration_seconds,
            reason=reason,
            grace_seconds=config.claims.grace_period_seconds,
            custody_id=custody_id,
            default_custody_id=_cli_custody_id(),
            acknowledge_nonfunctional=acknowledge_nonfunctional,
        )
    except UnknownSBCError as exc:
        click.echo(f"Error: {exc}", err=True)
        sys.exit(1)
    except NonfunctionalUnacknowledgedError as exc:
        _refuse_nonfunctional(
            ctx, manager, config, exc, custody_id or _cli_custody_id()
        )
    except ClaimConflict as exc:
        if actor.holds(exc.claim):
            _refuse_own_claim(
                sbc_name,
                exc.claim,
                manager=manager,
                config=config,
                custody_id=custody_id,
            )
        _refuse_claimed(sbc_name, exc.claim, override_hint=False)
    except _channel_busy_error() as exc:
        click.echo(f"Error: {exc}", err=True)
        sys.exit(1)

    expires = timeutil.local(claim.expires_at)
    click.echo(
        f"Claimed '{sbc_name}' as '{claim.agent_name}' until {expires} "
        f"({_format_remaining(int(claim.time_remaining.total_seconds()))} from now)"
    )
    if claim.acknowledged_release is not None:
        click.echo(
            "Acknowledged: the board's last release said it is not functional "
            "(recorded in the activity log)."
        )
    _show_claim_custody(manager, config, sbc_name, claim.custody_id)


def _refuse_nonfunctional(
    ctx: click.Context,
    manager: ResourceManager,
    config: Config,
    exc,
    custody_id: str,
) -> None:
    """Exit 1: the board requires an acknowledgement after its last
    release said it is not functional (#84 §7). Recorded as a claim
    refusal (``nonfunctional_unacknowledged``). First the custody notice a
    successful claim would have printed (for ``custody_id``, the claim's
    identity: --custody-id, else cli:<user>; a failed lookup is a one-line
    notice), then the error and the flag to pass."""
    manager.record_claim_refusal(
        exc.sbc_name,
        "nonfunctional_unacknowledged",
        attempted=_labctl_command(ctx),
        released_claim=exc.release.claim_id,
    )
    _show_claim_custody(manager, config, exc.sbc_name, custody_id)
    click.echo(f"Error: {exc.message_for('--acknowledge-nonfunctional')}.", err=True)
    click.echo(
        f"Hint: once you have read the above, run 'labctl claim {exc.sbc_name} "
        "--acknowledge-nonfunctional ...' (with your other options).",
        err=True,
    )
    sys.exit(1)


# --- Custody (#84) ---

# What every full custody display says: "no activity" is "none on record"
# (the web dashboard's timeline says it too).
_CUSTODY_RECORDED_ONLY = CUSTODY_RECORDED_ONLY
# How many holders, actors and declared changes per holder the claim
# notice lists ('labctl custody' lists them all).
_CLAIM_CUSTODY_LINES = 5


# record-change's --category choices (#86): ChangeCategory's values.
_CHANGE_CATEGORIES = [c.value for c in ChangeCategory]


def _cli_custody_id() -> str:
    """The CLI user's custody identity when they name none (#84 §1): the
    activity-log actor of their commands, ``cli:<user>``."""
    return f"cli:{_cli_user()}"


def _custody_holder_line(holder: dict) -> str:
    """One ``holders_since`` entry on a line: agent, custody ID, window,
    how it ended, functional."""
    end = holder.get("ended_at")
    window = (
        f"{timeutil.db_local(holder.get('acquired_at'))} → "
        f"{timeutil.db_local(end) if end else 'now'}"
    )
    statement = holder.get("statement")
    if statement is not None:
        how = f"{holder.get('ended')}, functional: {statement.get('functional')}"
    elif holder.get("ended") == "active":
        how = "holds it now"
    else:
        how = holder.get("note") or str(holder.get("ended"))
    return f"{holder.get('agent_name')} [{holder.get('custody_id')}] {window}: {how}"


def _custody_actions_line(entry: dict) -> str:
    """One ``actions_since`` entry on a line: the actor and its counts."""
    counts = ", ".join(
        f"{label} x{count}" for label, count in (entry.get("counts") or {}).items()
    )
    via = f" (on '{entry['via']}', which shares hardware)" if entry.get("via") else ""
    return f"{entry.get('actor')}: {counts}{via}"


def _custody_since_text(block: dict, since: str | None = None) -> str:
    """Where the custody record starts, for people."""
    baseline = block.get("baseline")
    if since is not None:
        text = f"since {timeutil.db_local(baseline)}"
    elif baseline:
        text = f"since your release at {timeutil.db_local(baseline)}"
    else:
        return "(no earlier claim of yours on record)"
    if not block.get("history_complete"):
        text += " (before the history labctl keeps: anything may have happened)"
    return text


def _more_count(more: object) -> int:
    """How many entries a compact block left out: its ``holders_more`` or
    ``actions_more`` ("+N more: get_custody"); 0 without one."""
    found = re.match(r"\+(\d+) ", more) if isinstance(more, str) else None
    return int(found.group(1)) if found else 0


def _print_custody_lists(block: dict, limit: int | None) -> None:
    """The holders (each with its declared changes), then the actions
    outside their claims: ``limit`` of each, and of each holder's changes
    (None: all), then how many more (with those a compact block left
    out)."""
    holders = block.get("holders_since") or []
    for holder in holders[:limit]:
        click.echo(f"  held by {_custody_holder_line(holder)}")
        _print_compact_changes(holder, limit)
    hidden = len(holders[limit:] if limit is not None else [])
    hidden += _more_count(block.get("holders_more"))
    if hidden:
        click.echo(f"  +{hidden} more holder(s)")
    actions = block.get("actions_since") or []
    for entry in actions[:limit]:
        click.echo(f"  outside those claims, {_custody_actions_line(entry)}")
    hidden = len(actions[limit:] if limit is not None else [])
    hidden += _more_count(block.get("actions_more"))
    if hidden:
        click.echo(f"  +{hidden} more actor(s)")


def _hanging(text: object, indent: str) -> str:
    """``text`` with each line after the first indented by ``indent``, so
    that a multi-line description stays visibly one entry. Single-line
    text is unchanged. Lines are split on "\\n" (after "\\r\\n" becomes
    "\\n") only, not on the other separators str.splitlines() knows;
    trailing line breaks are dropped and a blank line gets no indent."""
    lines = str(text).replace("\r\n", "\n").rstrip("\n").split("\n")
    return "\n".join([lines[0]] + [indent + line if line else "" for line in lines[1:]])


def _print_compact_changes(holder: dict, limit: int | None = None) -> None:
    """A compact block's holder's declared changes (#86): the first
    ``limit`` (None: all) each on a line, then how many more; or their
    count when the block had no room for the texts. Nothing for a holder
    that declared none (no ``changes`` key)."""
    changes = holder.get("changes")
    if isinstance(changes, int) and not isinstance(changes, bool):
        click.echo(f"    declared {changes} change(s): see 'labctl custody'")
        return
    changes = changes if isinstance(changes, list) else []
    for change in changes[:limit]:
        line = f"    declared [{change.get('category')}] {change.get('description')}"
        if change.get("revert_hint"):
            line += f" (revert: {change['revert_hint']})"
        click.echo(_hanging(line, "      "))
    hidden = len(changes[limit:]) if limit is not None else 0
    if hidden:
        click.echo(f"    +{hidden} more declared change(s): see 'labctl custody'")


def _show_claim_custody(
    manager: ResourceManager, config: Config, sbc_name: str, custody_id: str
) -> None:
    """The custody notice after a claim, for ``custody_id``: the compact
    block, which has as much as the notice shows. The claim is already
    made (or held): a failed custody lookup is a one-line notice, not a
    failed command."""
    try:
        block = manager.get_custody(
            sbc_name,
            custody_id,
            retention_days=config.claims.auto_prune_released_after_days,
        )
    except Exception as exc:  # the claim stands; say why custody is missing
        click.echo(f"Custody unavailable: {exc}")
        return
    _print_claim_custody(sbc_name, block)


def _print_claim_custody(sbc_name: str, block: dict) -> None:
    """The custody notice after a claim: one line without activity; with
    activity, also the holders, each holder's declared changes and the
    actors outside their claims (at most _CLAIM_CUSTODY_LINES of each,
    then how many more), and where the details are. Then the warning, if
    any."""
    if not block["activity_since_your_release"]:
        click.echo(
            "Custody: no activity recorded since your release at "
            f"{timeutil.db_local(block.get('baseline'))}."
        )
    else:
        click.echo(f"Custody: activity recorded {_custody_since_text(block)}")
        _print_custody_lists(block, _CLAIM_CUSTODY_LINES)
        click.echo(f"  Details: labctl custody {sbc_name}")
    if block.get("warning"):
        click.echo(f"  Warning: {block['warning']}")


def _observed_text(observed: object) -> str:
    """The state labctl recorded at a release, on one line."""
    if not isinstance(observed, dict):
        return "nothing"
    parts = []
    power = observed.get("power")
    if isinstance(power, dict):
        parts.append(f"power {power.get('state')}")
    sdwire = observed.get("sdwire")
    if isinstance(sdwire, dict):
        parts.append(f"SD card on {sdwire.get('position') or 'unknown'}")
    image = observed.get("image_flashed")
    if isinstance(image, dict):
        parts.append(f"flashed {image.get('image')}")
    for relay in observed.get("relays") or []:
        if isinstance(relay, dict):
            parts.append(f"{relay.get('purpose')} {relay.get('state') or 'unknown'}")
    return ", ".join(parts) or "nothing"


def _print_custody(
    sbc_name: str, custody_id: str, since: str | None, block: dict
) -> None:
    """'labctl custody' as text: the full block."""
    from labctl.core.models import normalize_custody_key

    custody_id = normalize_custody_key(custody_id)  # as looked up: printable
    activity = "Activity" if block["activity_since_your_release"] else "No activity"
    click.echo(f"Custody of '{sbc_name}' for {custody_id}")
    click.echo(f"  {activity} recorded {_custody_since_text(block, since)}")
    if block.get("warning"):
        click.echo(f"  Warning: {block['warning']}")
    holders = block.get("holders_since") or []
    click.echo(f"Holders since: {len(holders) or 'none'}")
    for holder in holders:
        click.echo(f"  {_custody_holder_line(holder)}")
        if holder.get("reason"):
            click.echo(f"      reason: {holder['reason']}")
        statement = holder.get("statement") or {}
        if statement.get("summary"):
            click.echo(_hanging(f"      summary: {statement['summary']}", " " * 8))
        if statement.get("functional_state"):
            click.echo(
                _hanging(f"      at power-on: {statement['functional_state']}", " " * 8)
            )
        if "observed" in holder:
            click.echo(
                f"      recorded at release: {_observed_text(holder['observed'])}"
            )
        for change in holder.get("changes") or []:
            at = timeutil.db_local(change.get("recorded_at"))
            click.echo(
                _hanging(
                    f"      declared [{change.get('category')}] at {at}: "
                    f"{change.get('description')}",
                    " " * 8,
                )
            )
            if change.get("revert_hint"):
                click.echo(
                    _hanging(f"        revert: {change['revert_hint']}", " " * 10)
                )
    actions = block.get("actions_since") or []
    click.echo(f"Actions outside those claims: {len(actions) or 'none'}")
    for entry in actions:
        click.echo(f"  {_custody_actions_line(entry)}")
    fingerprint = block.get("last_fingerprint")
    click.echo(f"Last fingerprint: {'' if fingerprint else 'none'}".rstrip())
    for key, value in (fingerprint or {}).items():
        click.echo(f"  {key} = {value}")
    click.echo(_CUSTODY_RECORDED_ONLY)


def _open_claim_or_none(manager: ResourceManager, sbc_name: str) -> Claim | None:
    """The board's open claim; None without one or for an unknown board
    (the caller reports that)."""
    try:
        return manager.get_open_claim(sbc_name)
    except Exception:  # noqa: BLE001 - an unknown board is reported later
        return None


@main.command("custody")
@click.argument("sbc_name")
@click.option(
    "--since",
    default=None,
    help=(
        "Report from this ISO-8601 time (with an offset, or UTC) instead "
        "of your last release"
    ),
)
@click.option(
    "--custody-id",
    default=None,
    help=(
        "Whose custody to report (default: yours: your open claim's "
        "custody ID when you hold the board, else cli:<user>)"
    ),
)
@click.option("--json", "json_out", is_flag=True, help="Print the record as JSON")
@click.pass_context
def custody_cmd(
    ctx: click.Context,
    sbc_name: str,
    since: str | None,
    custody_id: str | None,
    json_out: bool,
) -> None:
    """Show what labctl recorded about an SBC since your last claim ended.

    The holders since then (with their release statements), actions
    outside their claims, the last fingerprint and any warning. Only
    activity recorded through labctl is shown, not changes over SSH to the
    board's OS, direct ser2net connections, or at the bench.
    """
    from labctl.core.custody import custody_identity
    from labctl.core.models import InvalidCustodyIdError, UnknownSBCError

    config: Config = ctx.obj["config"]
    if since is not None and not since.strip():
        since = None  # blank means none, as a blank --custody-id does
    manager = _get_manager(ctx)
    if custody_id is None or not custody_id.strip():
        # Yours, by the rule every surface follows: your open claim's
        # custody_id when you hold the board (this user's CLI session),
        # else cli:<user>.
        held = _open_claim_or_none(manager, sbc_name)
        custody_id, _ = custody_identity(
            held,
            held is not None and held.session_id == _cli_session_id(),
            None,
            _cli_custody_id(),
        )
    try:
        block = manager.get_custody(
            sbc_name,
            custody_id,
            since=since,
            full=True,
            retention_days=config.claims.auto_prune_released_after_days,
        )
    except UnknownSBCError as exc:
        click.echo(f"Error: {exc}", err=True)
        sys.exit(1)
    except InvalidCustodyIdError as exc:  # a ValueError: caught first
        raise click.BadParameter(str(exc), param_hint="'--custody-id'")
    except ValueError as exc:
        raise click.BadParameter(str(exc), param_hint="'--since'")
    if json_out:
        click.echo(json.dumps({"sbc_name": sbc_name, **block}, indent=2))
        return
    _print_custody(sbc_name, custody_id, since, block)


def _parse_fingerprint(pairs: tuple[str, ...]) -> dict | None:
    """``--fingerprint KEY=VALUE`` options as a dict (None without any).
    The key ends at the first ``=``. A pair without one, an empty key or
    a key given twice is a usage error."""
    if not pairs:
        return None
    fingerprint: dict[str, str] = {}
    for pair in pairs:
        key, sep, value = pair.partition("=")
        if not sep or not key.strip():
            raise click.BadParameter(
                f"{pair!r} is not KEY=VALUE", param_hint="'--fingerprint'"
            )
        if key in fingerprint:
            raise click.BadParameter(
                f"key {key!r} is given twice", param_hint="'--fingerprint'"
            )
        fingerprint[key] = value
    return fingerprint


@main.command("release")
@click.argument("sbc_name")
@click.option("--summary", default=None, help="What you did to the board")
@click.option(
    "--functional-state", default=None, help="What the board does now at power-on"
)
@click.option(
    "--functional",
    type=click.Choice(["yes", "no", "unknown"], case_sensitive=False),
    default=None,
    help="Whether the board works as you leave it (default: unknown)",
)
@click.option(
    "--fingerprint",
    "fingerprint_pairs",
    multiple=True,
    metavar="KEY=VALUE",
    help=(
        "A fact the next holder can check against the board, e.g. "
        "'kernel=6.6.1' (repeatable)"
    ),
)
@click.pass_context
def release_cmd(
    ctx: click.Context,
    sbc_name: str,
    summary: str | None,
    functional_state: str | None,
    functional: str | None,
    fingerprint_pairs: tuple[str, ...],
) -> None:
    """Release a claim on an SBC.

    The release statement (--summary, --functional-state, --functional,
    --fingerprint) is shown to the board's next holder. An invalid one is
    refused and nothing is released.
    """
    from labctl.core.models import (
        ClaimNotFoundError,
        InvalidReleaseStatementError,
        NotClaimantError,
        ReleaseStatement,
        UnknownSBCError,
    )

    try:
        statement = ReleaseStatement(
            summary=summary,
            functional_state=functional_state,
            functional=functional,
            fingerprint=_parse_fingerprint(fingerprint_pairs),
        )
    except InvalidReleaseStatementError as exc:
        option = "--" + exc.field.replace("_", "-")
        raise click.BadParameter(
            f"{exc}. Nothing was released.", param_hint=f"'{option}'"
        )

    manager = _get_manager(ctx)
    try:
        released = manager.release_claim(
            sbc_name, _cli_session_id(), statement=statement
        )
    except (ClaimNotFoundError, NotClaimantError, UnknownSBCError) as exc:
        if isinstance(exc, NotClaimantError):
            manager.record_not_claimant(sbc_name, _labctl_command(ctx))
        click.echo(f"Error: {exc}", err=True)
        sys.exit(1)
    click.echo(f"Released claim on '{sbc_name}'")
    click.echo(_recorded_line(released))


@main.command("record-change")
@click.argument("sbc_name")
@click.argument("description")
@click.option(
    "--category",
    default=None,
    # Required, but neither required=True nor click.Choice: click would
    # say "Missing option" without the list, and echo a bad value whole.
    # ChangeDeclaration refuses both, with the valid list (a bad value
    # quoted shortened).
    metavar="[" + "|".join(_CHANGE_CATEGORIES) + "]",
    help=(
        "Required. One of: software (packages, services, files on the board's OS), "
        "boot (boot entries, boot order, bootloader config), storage "
        "(images written, partitions, filesystems), firmware, config "
        "(network or other settings), hardware (cables, attached "
        "peripherals), other"
    ),
)
@click.option(
    "--revert-hint",
    default=None,
    help="How to undo the change (at most 1024 bytes as UTF-8)",
)
@click.option("--json", "json_out", is_flag=True, help="Print the change as JSON")
@click.pass_context
def record_change_cmd(
    ctx: click.Context,
    sbc_name: str,
    description: str,
    category: str | None,
    revert_hint: str | None,
    json_out: bool,
) -> None:
    """Declare a change you made to an SBC you hold.

    Later holders see it under your claim in their custody notice and in
    'labctl custody'. You must hold the board's claim ('labctl claim').
    DESCRIPTION says what you changed (at most 1024 bytes as UTF-8).
    """
    from labctl.core.models import (
        ClaimNotFoundError,
        InvalidChangeError,
        NotClaimantError,
        TooManyChangesError,
        UnknownSBCError,
    )

    manager = _get_manager(ctx)
    try:
        change = manager.record_change(
            sbc_name, _cli_session_id(), category, description, revert_hint
        )
    except InvalidChangeError as exc:
        hint = {
            "category": "--category",
            "description": "DESCRIPTION",
        }.get(exc.field, "--revert-hint")
        raise click.BadParameter(
            f"{exc}. Nothing was recorded.", param_hint=f"'{hint}'"
        )
    except (
        ClaimNotFoundError,
        NotClaimantError,
        TooManyChangesError,
        UnknownSBCError,
    ) as exc:
        if isinstance(exc, NotClaimantError):
            manager.record_not_claimant(sbc_name, _labctl_command(ctx))
        message = f"Error: {exc}"
        if isinstance(exc, ClaimNotFoundError):
            message += f". Claim it first with 'labctl claim {sbc_name}'."
        if isinstance(exc, TooManyChangesError):
            message = "Error: " + exc.text("'labctl release --summary'")
        click.echo(message, err=True)
        sys.exit(1)
    if json_out:
        click.echo(json.dumps({"sbc_name": sbc_name, **change.to_dict()}, indent=2))
        return
    click.echo(f"Recorded {change.category} change on '{sbc_name}' (#{change.id})")


def _recorded_line(claim: Claim) -> str:
    """What a release recorded, on one line: the statement, then the state
    labctl knew (only the parts there are)."""
    parts = [f"functional={claim.release_functional or 'unknown'}"]
    if claim.release_summary:
        summary = claim.release_summary
        if len(summary) > 60:
            summary = summary[:60] + "…"
        parts.append(f"summary: {summary}")
    if claim.release_fingerprint:
        parts.append(f"fingerprint: {len(claim.release_fingerprint)} keys")
    line = "Recorded: " + ", ".join(parts)
    observed = claim.release_observed or {}
    seen = []
    power = observed.get("power")
    if isinstance(power, dict) and power.get("state"):
        seen.append(f"power={power['state']}")
    sdwire = observed.get("sdwire")
    if isinstance(sdwire, dict):
        seen.append(f"sdwire={sdwire.get('position') or 'unknown'}")
    image = observed.get("image_flashed")
    if isinstance(image, dict) and image.get("image"):
        seen.append(f"image={image['image']}")
    if seen:
        line += "; observed: " + ", ".join(seen)
    return line


@main.command("renew")
@click.argument("sbc_name")
@click.option(
    "--duration",
    "-d",
    default=None,
    help="New duration (default: keep previous duration but reset from now)",
)
@click.pass_context
def renew_cmd(ctx: click.Context, sbc_name: str, duration: str | None) -> None:
    """Extend an active claim's deadline."""
    from labctl.core.models import (
        ClaimNotFoundError,
        NotClaimantError,
        UnknownSBCError,
    )

    manager = _get_manager(ctx)
    duration_seconds = None
    if duration is not None:
        duration_seconds = _validate_duration(ctx, _parse_duration(duration))

    try:
        claim = manager.renew_claim(
            sbc_name, _cli_session_id(), duration_seconds=duration_seconds
        )
    except (ClaimNotFoundError, NotClaimantError, UnknownSBCError) as exc:
        if isinstance(exc, NotClaimantError):
            manager.record_not_claimant(sbc_name, _labctl_command(ctx))
        click.echo(f"Error: {exc}", err=True)
        sys.exit(1)

    expires = timeutil.local(claim.expires_at)
    click.echo(f"Renewed claim on '{sbc_name}' until {expires}")


@main.command("force-release")
@destructive_command("Force-release another user's claim")
@click.argument("sbc_name")
@click.option("--reason", "-r", required=True, help="Why the override is needed")
@click.pass_context
def force_release_cmd(ctx: click.Context, sbc_name: str, reason: str) -> None:
    """Override — forcibly release an SBC's active claim, whoever holds it.

    Recorded in the activity log with the reason.
    """
    from labctl.core.models import (
        ClaimNotFoundError,
        InvalidClaimTextError,
        UnknownSBCError,
    )

    manager = _get_manager(ctx)
    try:
        released = manager.force_release_claim(
            sbc_name, reason, released_by=_default_agent_name()
        )
    except InvalidClaimTextError as exc:
        _refuse_claim_text(exc, "Nothing was released.")
    except (ClaimNotFoundError, UnknownSBCError) as exc:
        click.echo(f"Error: {exc}", err=True)
        sys.exit(1)
    click.echo(
        f"Force-released claim on '{sbc_name}' "
        f"(was held by '{released.agent_name}'): {reason}"
    )


@main.command("request-release")
@click.argument("sbc_name")
@click.option("--reason", "-r", required=True, help="Why you need the SBC")
@click.pass_context
def request_release_cmd(ctx: click.Context, sbc_name: str, reason: str) -> None:
    """Politely ask the current claimant to release an SBC."""
    from labctl.core.models import (
        ClaimNotFoundError,
        InvalidClaimTextError,
        UnknownSBCError,
    )

    manager = _get_manager(ctx)
    try:
        manager.record_release_request(
            sbc_name, requested_by=_default_agent_name(), reason=reason
        )
    except InvalidClaimTextError as exc:
        _refuse_claim_text(exc, "Nothing was recorded.")
    except (ClaimNotFoundError, UnknownSBCError) as exc:
        click.echo(f"Error: {exc}", err=True)
        sys.exit(1)
    click.echo(
        f"Release request recorded on '{sbc_name}'. "
        f"Claimant will see it on their next operation."
    )


@main.group("claims")
def claims_group() -> None:
    """Inspect active and past claims."""


@claims_group.command("list")
@click.pass_context
def claims_list_cmd(ctx: click.Context) -> None:
    """List all active claims across the lab."""
    manager = _get_manager(ctx)
    claims = manager.list_active_claims()
    if not claims:
        click.echo("No active claims.")
        return
    click.echo(f"{len(claims)} active claim(s):")
    for claim in claims:
        _print_claim_row(claim)


@claims_group.command("show")
@click.argument("sbc_name")
@click.pass_context
def claims_show_cmd(ctx: click.Context, sbc_name: str) -> None:
    """Show the active claim on an SBC, including pending release requests."""
    from labctl.core.models import UnknownSBCError

    manager = _get_manager(ctx)
    try:
        claim = manager.get_active_claim(sbc_name)
    except UnknownSBCError as exc:
        click.echo(f"Error: {exc}", err=True)
        sys.exit(1)
    if claim is None:
        click.echo(f"No active claim on '{sbc_name}'.")
        return
    _print_claim_row(claim)


@claims_group.command("history")
@click.argument("sbc_name")
@click.option(
    "--last",
    "-n",
    type=int,
    default=10,
    show_default=True,
    help="How many entries to show",
)
@click.pass_context
def claims_history_cmd(ctx: click.Context, sbc_name: str, last: int) -> None:
    """Show past claims for an SBC."""
    from labctl.core.models import UnknownSBCError

    manager = _get_manager(ctx)
    try:
        history = manager.list_claim_history(sbc_name, limit=last)
    except UnknownSBCError as exc:
        click.echo(f"Error: {exc}", err=True)
        sys.exit(1)
    if not history:
        click.echo(f"No claim history for '{sbc_name}'.")
        return
    click.echo(f"Last {len(history)} claim(s) on '{sbc_name}':")
    for claim in history:
        reason_str = claim.release_reason.value if claim.release_reason else "unknown"
        acquired = timeutil.local(claim.acquired_at)
        released = timeutil.local(claim.released_at)
        click.echo(
            f"  {claim.agent_name} ({claim.session_kind}): "
            f"{acquired} → {released}  [{reason_str}]"
        )
        if claim.reason:
            click.echo(f"      reason: {claim.reason}")


@claims_group.command("expire")
@click.pass_context
def claims_expire_cmd(ctx: click.Context) -> None:
    """Run one sweep: release expired claims and dead-session claims.

    Also prunes released claims older than
    claims.auto_prune_released_after_days, and activity events older than
    30 days, as the MCP server's sweep does.

    Suitable for cron / systemd timer (e.g. every 60 seconds).
    """
    config: Config = ctx.obj["config"]
    manager = _get_manager(ctx)
    counts = manager.sweep_claims(
        config.claims.grace_period_seconds,
        config.claims.auto_prune_released_after_days,
    )
    expired, dead, pruned = counts["expired"], counts["dead"], counts["pruned"]
    parts = []
    if expired or dead:
        parts.append(f"{expired} expired + {dead} dead-session released")
    if pruned:
        parts.append(f"{pruned} old claim(s) pruned")
    if counts["activity_pruned"]:
        parts.append(f"{counts['activity_pruned']} old activity event(s) pruned")
    if parts:
        click.echo("; ".join(parts))
    else:
        click.echo("No stale claims found")


@claims_group.command("stats")
@click.pass_context
def claims_stats_cmd(ctx: click.Context) -> None:
    """Show aggregate claim statistics."""
    manager = _get_manager(ctx)
    m = manager.get_claim_metrics()
    click.echo(f"Total claims:     {m['total']}")
    click.echo(f"  Active:         {m['active']}")
    click.echo(f"  Released:       {m['released']}")
    click.echo(f"  Expired:        {m['expired']}")
    click.echo(f"  Force-released: {m['force_released']}")
    click.echo(f"  Session-lost:   {m['session_lost']}")
    if m["avg_duration_seconds"] is not None:
        avg = m["avg_duration_seconds"]
        if avg >= 3600:
            click.echo(f"  Avg duration:   {avg // 3600}h {(avg % 3600) // 60}m")
        elif avg >= 60:
            click.echo(f"  Avg duration:   {avg // 60}m {avg % 60}s")
        else:
            click.echo(f"  Avg duration:   {avg}s")


# --- Export/Import Commands ---


@main.command("export")
@click.option(
    "--format",
    "-f",
    "fmt",
    type=click.Choice(["yaml", "json"]),
    default="yaml",
    help="Output format (default: yaml)",
)
@click.option(
    "--output",
    "-o",
    type=click.Path(path_type=Path),
    help="Output file (default: stdout)",
)
@click.pass_context
def export_cmd(ctx: click.Context, fmt: str, output: Path | None) -> None:
    """Export all SBC configurations.

    Includes serial adapters, and each SBC's serial ports, network
    addresses, power plug and SDWire (nothing is written when there are no
    SBCs), and custody_ack_required: true for a board that requires an
    acknowledgement to claim it after a 'not functional' release (left
    out when off). Actuators, bindings and the per-SBC cycle delay are not
    exported.
    """
    import json

    import yaml

    manager = _get_manager(ctx)
    sbcs = manager.list_sbcs()

    if not sbcs:
        click.echo("No SBCs to export.")
        return

    # Build export data — serial devices first
    serial_devices = manager.list_serial_devices()
    data = {}

    if serial_devices:
        data["serial_devices"] = []
        for sd in serial_devices:
            sd_data = {"name": sd.name, "usb_path": sd.usb_path}
            if sd.vendor:
                sd_data["vendor"] = sd.vendor
            if sd.model:
                sd_data["model"] = sd.model
            if sd.serial_number:
                sd_data["serial_number"] = sd.serial_number
            data["serial_devices"].append(sd_data)

    data["sbcs"] = []
    for sbc in sbcs:
        sbc_data = {
            "name": sbc.name,
            "project": sbc.project,
            "description": sbc.description,
            "ssh_user": sbc.ssh_user,
            "status": sbc.status.value,
        }
        if sbc.custody_ack_required:
            # Only when on, so an export of default boards is unchanged.
            sbc_data["custody_ack_required"] = True

        # Add serial ports
        if sbc.serial_ports:
            sbc_data["serial_ports"] = []
            for port in sbc.serial_ports:
                port_data = {
                    "type": port.port_type.value,
                    "device": port.device_path,
                    "tcp_port": port.tcp_port,
                    "baud_rate": port.baud_rate,
                }
                if port.alias:
                    port_data["alias"] = port.alias
                if port.serial_device:
                    port_data["serial_device"] = port.serial_device.name
                sbc_data["serial_ports"].append(port_data)

        # Add network addresses
        if sbc.network_addresses:
            sbc_data["network_addresses"] = []
            for addr in sbc.network_addresses:
                addr_data = {
                    "type": addr.address_type.value,
                    "ip": addr.ip_address,
                }
                if addr.mac_address:
                    addr_data["mac"] = addr.mac_address
                if addr.hostname:
                    addr_data["hostname"] = addr.hostname
                sbc_data["network_addresses"].append(addr_data)

        # Add power plug
        if sbc.power_plug:
            sbc_data["power_plug"] = {
                "type": sbc.power_plug.plug_type.value,
                "address": sbc.power_plug.address,
                "index": sbc.power_plug.plug_index,
            }

        # Add SDWire
        if sbc.sdwire:
            sbc_data["sdwire"] = {
                "name": sbc.sdwire.name,
                "serial_number": sbc.sdwire.serial_number,
                "device_type": sbc.sdwire.device_type,
            }

        data["sbcs"].append(sbc_data)

    # Format output
    if fmt == "yaml":
        content = yaml.dump(data, default_flow_style=False, sort_keys=False)
    else:
        content = json.dumps(data, indent=2)

    if output:
        output.write_text(content)
        click.echo(f"Exported {len(sbcs)} SBC(s) to {output}")
    else:
        click.echo(content)


def _check_import_claims(ctx, data, update: bool, override: bool) -> None:
    """Claim-check every board an import changes, and the boards already
    wired to the hardware it assigns, before it changes anything."""
    if not ctx.obj["config"].claims.enabled or not isinstance(data, dict):
        return
    manager = _get_manager(ctx)
    for sbc_data in data.get("sbcs") or []:
        name = sbc_data.get("name") if isinstance(sbc_data, dict) else None
        if not name:
            continue
        if manager.get_sbc_by_name(name):
            if not update:
                continue  # skipped
            _check_claim_cli(ctx, name, override, shared=False)
        hardware = []
        plug = sbc_data.get("power_plug")
        if isinstance(plug, dict) and plug.get("type") and plug.get("address"):
            try:
                index = int(plug.get("index", 1))
            except (TypeError, ValueError):
                index = 0  # unreadable: check every outlet on the address
            hardware.append({"plug": (str(plug["type"]), str(plug["address"]), index)})
        for port in sbc_data.get("serial_ports") or []:
            if isinstance(port, dict) and port.get("device"):
                sd = port.get("serial_device")
                sd = manager.get_serial_device_by_name(sd) if sd else None
                hardware.append(
                    {
                        "serial_device_path": port["device"],
                        "serial_device_id": sd.id if sd else None,
                    }
                )
        sdwire = sbc_data.get("sdwire")
        if isinstance(sdwire, dict) and sdwire.get("name"):
            device = manager.get_sdwire_device_by_name(sdwire["name"])
            if device:
                hardware.append({"sdwire_device_id": device.id})
        for hw in hardware:
            _check_shared_hardware_cli(ctx, name, override, **hw)


@main.command("import")
@override_claim_option
@click.argument("file", type=click.Path(exists=True, path_type=Path))
@click.option(
    "--update", "-u", is_flag=True, help="Update existing SBCs instead of skipping"
)
@click.pass_context
def import_cmd(
    ctx: click.Context, file: Path, update: bool, override_claim: bool
) -> None:
    """Import SBC configurations from file.

    Refuses, before changing anything, when it would update a board
    another user has claimed or give a board hardware (plug, SDWire,
    serial port) of one, unless --override-claim.

    A board's custody_ack_required (true or false) is applied when the
    file has it; without it, the setting is left as it is.
    """
    import json

    import yaml

    manager = _get_manager(ctx)

    # Load file
    content = file.read_text()
    if file.suffix in [".yaml", ".yml"]:
        data = yaml.safe_load(content)
    elif file.suffix == ".json":
        data = json.loads(content)
    else:
        # Try YAML first, then JSON
        try:
            data = yaml.safe_load(content)
        except Exception:
            data = json.loads(content)

    _check_import_claims(ctx, data, update, override_claim)

    # Import serial devices first (must exist before port references)
    for sd_data in data.get("serial_devices", []):
        sd_name = sd_data.get("name")
        if not sd_name:
            continue
        existing_sd = manager.get_serial_device_by_name(sd_name)
        if existing_sd:
            if update:
                click.echo(f"  Serial device already exists: {sd_name}")
            continue
        try:
            manager.create_serial_device(
                name=sd_name,
                usb_path=sd_data.get("usb_path", ""),
                vendor=sd_data.get("vendor"),
                model=sd_data.get("model"),
                serial_number=sd_data.get("serial_number"),
            )
            click.echo(f"  Created serial device: {sd_name}")
        except Exception as e:
            click.echo(
                f"  Warning: Failed to create serial device {sd_name}: {e}", err=True
            )

    sbcs_data = data.get("sbcs", [])
    if not sbcs_data:
        click.echo("No SBCs found in import file.")
        return

    created = 0
    updated = 0
    skipped = 0

    for sbc_data in sbcs_data:
        name = sbc_data.get("name")
        if not name:
            click.echo("Warning: Skipping SBC without name", err=True)
            skipped += 1
            continue

        existing = manager.get_sbc_by_name(name)

        if existing and not update:
            click.echo(f"  Skipping existing SBC: {name}")
            skipped += 1
            continue

        if existing:
            # Update existing
            manager.update_sbc(
                existing.id,
                project=sbc_data.get("project"),
                description=sbc_data.get("description"),
                ssh_user=sbc_data.get("ssh_user"),
            )
            sbc = manager.get_sbc(existing.id)
            click.echo(f"  Updated: {name}")
            updated += 1
        else:
            # Create new
            sbc = manager.create_sbc(
                name=name,
                project=sbc_data.get("project"),
                description=sbc_data.get("description"),
                ssh_user=sbc_data.get("ssh_user", "root"),
            )
            click.echo(f"  Created: {name}")
            created += 1

        # The acknowledgement setting (#84 §7): applied when the file says
        # true or false; absent leaves it (off for a new board).
        if "custody_ack_required" in sbc_data:
            ack = sbc_data["custody_ack_required"]
            if not isinstance(ack, bool):
                click.echo(
                    f"  Warning: {name}: custody_ack_required must be true or "
                    f"false, not {ack!r}; left unchanged",
                    err=True,
                )
            elif ack != sbc.custody_ack_required:
                sbc = manager.update_sbc(sbc.id, custody_ack_required=ack)

        # Import serial ports
        for port_data in sbc_data.get("serial_ports", []):
            sd_id = None
            sd_name = port_data.get("serial_device")
            if sd_name:
                sd = manager.get_serial_device_by_name(sd_name)
                if sd:
                    sd_id = sd.id
            try:
                manager.assign_serial_port(
                    sbc_id=sbc.id,
                    port_type=PortType(port_data["type"]),
                    device_path=port_data["device"],
                    tcp_port=port_data.get("tcp_port"),
                    baud_rate=port_data.get("baud_rate", 115200),
                    alias=port_data.get("alias"),
                    serial_device_id=sd_id,
                )
            except ValueError as e:  # e.g. TCP port or alias already in use
                click.echo(
                    f"  Warning: {name}: {port_data.get('type')} port not "
                    f"assigned: {e}",
                    err=True,
                )

        # Import network addresses
        for addr_data in sbc_data.get("network_addresses", []):
            manager.set_network_address(
                sbc_id=sbc.id,
                address_type=AddressType(addr_data["type"]),
                ip_address=addr_data["ip"],
                mac_address=addr_data.get("mac"),
                hostname=addr_data.get("hostname"),
            )

        # Import power plug
        if "power_plug" in sbc_data:
            plug_data = sbc_data["power_plug"]
            manager.assign_power_plug(
                sbc_id=sbc.id,
                plug_type=PlugType(plug_data["type"]),
                address=plug_data["address"],
                plug_index=plug_data.get("index", 1),
            )

        # Import SDWire assignment
        if "sdwire" in sbc_data:
            sw_data = sbc_data["sdwire"]
            sw_name = sw_data.get("name")
            if sw_name:
                # Ensure the SDWire device exists
                sw_device = manager.get_sdwire_device_by_name(sw_name)
                if not sw_device:
                    try:
                        sw_device = manager.create_sdwire_device(
                            name=sw_name,
                            serial_number=sw_data.get("serial_number", ""),
                            device_type=sw_data.get("device_type", "sdwirec"),
                        )
                    except Exception:
                        pass
                if sw_device:
                    try:
                        manager.assign_sdwire(sbc.id, sw_device.id)
                    except Exception:
                        pass

    click.echo(
        f"\nImport complete: {created} created, {updated} updated, {skipped} skipped"
    )


# --- Proxy Commands ---

# Global proxy manager instance (for CLI session)
_proxy_manager = None


def _get_proxy_manager(ctx: click.Context):
    """Get or create proxy manager from context."""
    global _proxy_manager
    if _proxy_manager is None:
        config: Config = ctx.obj["config"]
        from labctl.serial.proxy import ProxyManager

        _proxy_manager = ProxyManager(log_dir=config.proxy.log_dir)
    return _proxy_manager


@main.group("proxy")
def proxy_group() -> None:
    """Share one SBC's serial console with multiple viewers."""
    pass


@proxy_group.command("start")
@click.argument("sbc_name")
@click.option(
    "--port", "-p", type=int, help="Proxy port (auto-assigned if not specified)"
)
@click.option(
    "--allow-write",
    is_flag=True,
    help="Allow proxy clients to send input upstream. Default is read-only viewing.",
)
@click.option(
    "--reconnect/--exit-on-disconnect",
    default=True,
    show_default=True,
    help=(
        "Reconnect after upstream serial drops such as SBC reboots, or exit "
        "immediately when the upstream console disconnects."
    ),
)
@click.option(
    "--foreground",
    "-f",
    is_flag=True,
    help="Run in foreground (always; accepted for compatibility)",
)
@click.pass_context
def proxy_start_cmd(
    ctx: click.Context,
    sbc_name: str,
    port: int | None,
    allow_write: bool,
    reconnect: bool,
    foreground: bool,
) -> None:
    """Start a serial proxy for an SBC.

    Use this when several terminals need the same serial output without
    fighting over the direct console port. Viewers
    connect over TCP (e.g. nc or telnet); the proxy runs in the foreground
    until Ctrl+C.

    The proxy connects upstream to the SBC's serial console TCP port and
    fans the output out to all connected clients. Multiple clients can
    watch at once. By default the proxy is read-only; pass
    ``--allow-write`` to permit input, in which case the first client to
    send data gets write access and the others remain read-only.
    """
    import asyncio

    manager = _get_manager(ctx)
    config: Config = ctx.obj["config"]

    sbc = manager.get_sbc_by_name(sbc_name)
    if not sbc:
        click.echo(f"Error: SBC '{sbc_name}' not found", err=True)
        sys.exit(1)

    # Find console port
    console_port = sbc.console_port
    if not console_port:
        click.echo(f"Error: No console port assigned to '{sbc_name}'", err=True)
        click.echo("Use 'labctl port assign' to assign a serial port first.")
        sys.exit(1)

    if not console_port.tcp_port:
        click.echo("Error: Console port has no TCP port configured", err=True)
        sys.exit(1)

    # Determine proxy port
    if port is None:
        port = config.proxy.port_base
        # Find next available port (simple increment)
        proxy_mgr = _get_proxy_manager(ctx)
        port = proxy_mgr.get_next_port(config.proxy.port_base, config.proxy.port_range)

    click.echo(f"Starting proxy for {sbc_name}...")
    click.echo(f"  ser2net port: {console_port.tcp_port}")
    click.echo(f"  proxy port:   {port}")
    click.echo(
        f"  write access: {'enabled' if allow_write else 'disabled (read-only)'}"
    )
    if allow_write:
        click.echo(f"  write policy: {config.proxy.write_policy}")
    click.echo(f"  reconnect:    {'on' if reconnect else 'off'}")
    if config.proxy.log_dir:
        click.echo(f"  session logs: {config.proxy.log_dir}")
    click.echo()
    click.echo("Use this proxy port for shared serial viewing:")
    click.echo(f"  nc localhost {port}")
    click.echo(f"  telnet localhost {port}")
    click.echo()
    if allow_write:
        click.echo(
            "Multiple readers can watch simultaneously. The first client to type"
        )
        click.echo("gets write access; the rest remain read-only.")
    else:
        click.echo("Multiple readers can watch simultaneously.")
        click.echo("This proxy is read-only; no connected client can write upstream.")
    click.echo("Press Ctrl+C to stop the proxy")
    click.echo("-" * 40)

    async def run_proxy():
        from labctl.serial.proxy import SerialProxy

        proxy = SerialProxy(
            name=sbc_name,
            ser2net_host="localhost",
            ser2net_port=console_port.tcp_port,
            proxy_port=port,
            log_dir=config.proxy.log_dir if config.proxy.log_dir else None,
            write_policy=config.proxy.write_policy,
            max_clients=config.proxy.max_clients,
            allow_write=allow_write,
            reconnect_on_disconnect=reconnect,
        )

        try:
            await proxy.start()
            click.echo(f"Proxy running on port {port}")
            click.echo(f"Connect with: nc localhost {port}")

            # Keep running until cancelled
            while proxy.is_running:
                await asyncio.sleep(1)
        except OSError as e:
            if e.errno == 98:
                click.echo(
                    f"Error: Proxy port {port} is already in use. "
                    "Use --port to choose a different port.",
                    err=True,
                )
                sys.exit(1)
            raise
        except ConnectionError as e:
            click.echo(f"Error: {e}", err=True)
            sys.exit(1)
        except KeyboardInterrupt:
            pass
        finally:
            await proxy.stop()
            click.echo("Proxy stopped")

    try:
        asyncio.run(run_proxy())
    except KeyboardInterrupt:
        pass


@proxy_group.command("list")
@click.pass_context
def proxy_list_cmd(ctx: click.Context) -> None:
    """Describe the shared serial proxy workflow.

    Proxies are the multi-client serial-console path: one upstream
    serial connection, many local viewers. The current implementation
    runs them in the foreground, so there is nothing persistent to
    enumerate after the command exits.
    """
    # In the current implementation, proxies run in foreground
    # A proper daemon mode would require a separate process or service
    click.echo("Shared serial-console path: one SBC console, multiple viewers.")
    click.echo("Note: Proxy daemon mode not yet implemented.")
    click.echo("Use 'labctl proxy start <sbc>' to run a proxy in foreground.")
    click.echo("Each proxy runs until Ctrl+C.")


@main.command("sessions")
@click.argument("sbc_name", required=False)
@click.pass_context
def sessions_cmd(ctx: click.Context, sbc_name: str | None) -> None:
    """List connected proxy sessions.

    This is for the shared serial proxy, not direct console or
    serial_capture connections. Once proxy daemon mode exists, it will
    show who is currently attached to each SBC's shared serial feed.
    """
    # This would query a running proxy daemon for session info
    # For now, just show a placeholder message
    click.echo(
        "Shared serial proxy only: "
        "this does not track direct console or serial_capture."
    )
    click.echo(
        "Note: Session listing requires proxy daemon mode (not yet implemented)."
    )
    click.echo()
    click.echo("For now, use 'labctl proxy start <sbc>' for shared serial viewing.")
    click.echo("While it runs in foreground, client connects/disconnects are shown")
    click.echo("in the terminal and in the proxy session log files.")


# --- MCP Server ---


@main.group("mcp", invoke_without_command=True)
@click.option(
    "--http",
    "http_port",
    type=int,
    default=None,
    help="Run as HTTP server on this port (default: stdio transport)",
)
@click.option(
    "--host",
    default="127.0.0.1",
    show_default=True,
    help="Bind address for --http. Non-loopback addresses require auth.enabled "
    "with user API keys (clients send 'Authorization: Bearer <api_key>').",
)
@click.option(
    "--cert",
    default=None,
    help="TLS certificate file (PEM) for --http (default: mcp.cert_file).",
)
@click.option(
    "--key",
    default=None,
    help="TLS private key file (PEM) for --http (default: mcp.key_file).",
)
@click.option(
    "--check",
    is_flag=True,
    help="Run the startup checks for these options and exit without serving: "
    "reports whether HTTP clients need API keys, or why the server would "
    "refuse to start (exit status 1).",
)
@click.pass_context
def mcp_cmd(
    ctx: click.Context,
    http_port: int | None,
    host: str,
    cert: str | None,
    key: str | None,
    check: bool,
) -> None:
    """Start the MCP (Model Context Protocol) server.

    By default uses stdio transport for local AI tool integration
    (Claude Desktop, Claude Code, etc.). Use --http for HTTP; it binds
    127.0.0.1 unless --host is given.

    `labctl mcp ps` lists the servers running on this host.
    """
    if ctx.invoked_subcommand is not None:
        if http_port is not None or host != "127.0.0.1" or cert or key or check:
            raise click.UsageError(
                f"the server's options don't apply to '{ctx.invoked_subcommand}'"
            )
        return
    if (
        not http_port
        and ctx.get_parameter_source("host") is not click.core.ParameterSource.DEFAULT
    ):
        raise click.UsageError("--host only applies with --http PORT")
    if not http_port and (cert or key):
        raise click.UsageError("--cert/--key only apply with --http PORT")
    # The MCP server (and code it calls, e.g. Kasa credential lookup) loads
    # config itself, with no path, so `labctl -c FILE mcp` used to ignore
    # FILE. Export it, exclusively: like an explicit path, never a fallback
    # to ~/.config/labctl or /etc/labctl. (The server then snapshots it at
    # startup; over HTTP it refuses to start if FILE doesn't load.)
    if ctx.obj.get("config_path"):
        os.environ["LABCTL_CONFIG"] = str(ctx.obj["config_path"])
        os.environ["LABCTL_CONFIG_EXCLUSIVE"] = "1"
    try:
        from labctl.mcp_server import McpStartupError, run_server
    except ModuleNotFoundError as e:
        # Only translate a missing `mcp` SDK (the optional extra); any other
        # missing module is a real bug and should keep its traceback.
        if not is_missing(e, "mcp"):
            raise
        raise click.ClickException(missing_extra_message("mcp")) from e

    if check:
        _mcp_check(http_port, host, cert, key)
        return

    if http_port:
        click.echo(f"Starting MCP server (HTTP on {host}:{http_port})...")
        try:
            run_server(
                transport="http", http_port=http_port, host=host, cert=cert, key=key
            )
        except McpStartupError as e:
            raise click.ClickException(str(e)) from e
    else:
        # stdio mode — no output to stdout (it's the JSON-RPC channel)
        run_server(transport="stdio")


def _read_only_manager(config: Config) -> ResourceManager:
    from labctl.core.database import ReadOnlyDatabase

    db = ReadOnlyDatabase(
        config.database_path, timeout_seconds=config.database.timeout_seconds
    )
    return ResourceManager(db, base_tcp_port=config.serial.base_tcp_port)


@contextmanager
def _as_owner_of(path: Path):
    """As root, act as the owner of ``path`` meanwhile: even a read-only
    SQLite connection may create a WAL database's -wal and -shm files, and
    ones owned by root would lock the labctl services out of it."""
    if os.geteuid() != 0:
        yield
        return
    st = os.stat(path)
    gid = os.getegid()
    os.setegid(st.st_gid)
    try:
        os.seteuid(st.st_uid)
        try:
            yield
        finally:
            os.seteuid(0)
    finally:
        os.setegid(gid)


def _claims_by_server(ctx: click.Context, servers: list) -> str | None:
    """Fill in the claims each server's sessions hold. Returns why they
    aren't known, if they can't be read: the list is still useful. Only
    reads the database: as root (``sudo labctl mcp ps``) too, never
    migrates or writes it."""
    from labctl.core.database import DatabaseRefusedError

    try:
        config: Config = ctx.obj["config"]
        if not config.database_path.exists():  # don't create one
            return f"no database at {config.database_path}"
        manager = _read_only_manager(config)
        with _as_owner_of(config.database_path):
            manager.db.initialize()
            claims = manager.list_active_claims()
    except (click.ClickException, DatabaseRefusedError, sqlite3.Error, OSError) as e:
        return e.message if isinstance(e, click.ClickException) else str(e)
    by_pid = {s.pid: s for s in servers}
    for claim in claims:
        if claim.session_kind not in ("mcp-stdio", "mcp-http"):
            continue
        # The session ID names the server's PID and start: this process's,
        # unless that server is gone and the PID was reused.
        process = manager.session_process(claim.session_id)
        server = by_pid.get(process[0]) if process else None
        if server is not None and not manager.session_server_gone(claim.session_id):
            server.claims.append(claim)
    return None


def _server_claim_text(claim: Claim) -> str:
    until = timeutil.local(claim.expires_at, "%Y-%m-%d %H:%M %Z")
    held = "held for its session, now until" if claim.session_held else "until"
    return f"{claim.sbc_name} (by {claim.agent_name}, {held} {until})"


@mcp_cmd.command("ps")
@click.option("--json", "json_output", is_flag=True, help="Output as JSON")
@click.option(
    "--stop-stale",
    is_flag=True,
    help="Stop your own stdio servers that run an older build (SIGTERM). "
    "Never an HTTP server, nor one whose build isn't known.",
)
@click.option("--yes", "-y", is_flag=True, help=_YES_REQUIRED_HELP)
@click.pass_context
def mcp_ps_cmd(
    ctx: click.Context, json_output: bool, stop_stale: bool, yes: bool
) -> None:
    """List the running `labctl mcp` servers and the build each runs.

    A server keeps running the labctl it started with after an update.
    BUILD says "current" (runs the installed build), "old" (reconnect its
    session, or restart the HTTP service), "source" (runs from a source
    tree) or "unknown" (no record of its build, e.g. started before labctl
    kept one, or another user's).

    Where /proc hides other users' processes (hidepid), only your own
    servers are listed, without the HTTP service; run it with sudo for all.
    """
    from labctl import mcp_processes

    if yes and not stop_stale:
        raise click.UsageError("--yes only applies with --stop-stale")
    if stop_stale and json_output:
        raise click.UsageError("--json doesn't apply with --stop-stale")
    if not os.path.isdir(os.path.join(mcp_processes.PROC, "self")):
        raise click.ClickException("labctl mcp ps needs /proc (Linux)")
    servers = mcp_processes.list_servers()
    unread = _claims_by_server(ctx, servers)
    hidden = mcp_processes.others_hidden()
    if json_output:
        click.echo(
            json.dumps(
                {
                    "installed_build": build_id.installed_build(),
                    "claims_unavailable": unread,
                    "other_users_hidden": hidden,
                    "servers": [
                        {
                            "pid": s.pid,
                            "user": s.user,
                            "started_at": (
                                timeutil.iso(_from_epoch(s.started_at))
                                if s.started_at is not None
                                else None
                            ),
                            "transport": s.transport,
                            "port": s.port,
                            "status": s.status,
                            "build": s.build,
                            "installed_build": s.installed,
                            "note": s.note,
                            "session_id": s.session_id,
                            "claims": [c.to_dict() for c in s.claims],
                        }
                        for s in servers
                    ],
                },
                indent=2,
            )
        )
        return
    if hidden:
        click.echo(
            "Other users' servers, the labctl-mcp service among them, are hidden "
            "on this host and not listed; to see all: sudo labctl mcp ps"
        )
    if stop_stale:
        _stop_stale_servers(mcp_processes, servers, unread, yes)
        return
    installed = build_id.installed_build()
    click.echo(f"Installed build: {installed or 'none (running from a source tree)'}")
    if not servers:
        whose = " of yours" if hidden else ""
        click.echo(f"No labctl mcp servers{whose} are running.")
        return
    click.echo(
        f"{'PID':<9} {'USER':<10} {'STARTED':<20} {'TRANSPORT':<11} "
        f"{'BUILD':<8} SESSION"
    )
    for s in servers:
        _print_server(s)
    if unread:
        click.echo(f"Claims not shown: {unread}")
    if any(s.status == mcp_processes.OLD and s.transport == "stdio" for s in servers):
        click.echo(
            "Old stdio servers: reconnect their sessions (/mcp in Claude Code), "
            "or stop yours with 'labctl mcp ps --stop-stale'."
        )
    _print_old_http(mcp_processes, servers)


def _from_epoch(seconds: float):
    from datetime import datetime, timezone

    return datetime.fromtimestamp(seconds, timezone.utc)


def _server_transport(server) -> str:
    return f"http:{server.port}" if server.transport == "http" else "stdio"


def _print_server(s) -> None:
    started = (
        timeutil.local(_from_epoch(s.started_at), "%Y-%m-%d %H:%M:%S")
        if s.started_at is not None
        else "?"
    )
    click.echo(
        f"{s.pid:<9} {s.user:<10} {started:<20} {_server_transport(s):<11} "
        f"{s.status:<8} {s.session_id or '-'}"
    )
    if s.status == "old":
        click.echo(f"    runs {s.build}; installed {s.installed}")
    elif s.note:
        click.echo(f"    {s.note}")
    for claim in s.claims:
        click.echo(f"    holds {_server_claim_text(claim)}")


def _print_old_http(mcp_processes, servers: list) -> None:
    for s in servers:
        if s.status == mcp_processes.OLD and s.transport == "http":
            click.echo(
                f"HTTP server {s.pid} (port {s.port}) runs an old build: restart "
                f"it {mcp_processes.RESTART_HTTP}."
            )


def _stop_stale_servers(mcp_processes, servers: list, unread, yes: bool) -> None:
    """``labctl mcp ps --stop-stale``."""
    stale = [s for s in servers if s.stoppable]
    _print_old_http(mcp_processes, servers)
    others = sum(
        s.status == mcp_processes.OLD and s.transport == "stdio" and not s.stoppable
        for s in servers
    )
    if others:
        click.echo(f"{others} old stdio server(s) of other users: left alone.")
    unknown = sum(
        s.status == mcp_processes.UNKNOWN and s.transport == "stdio" for s in servers
    )
    if unknown:
        click.echo(
            f"{unknown} stdio server(s) whose build isn't known: left alone "
            "(see labctl mcp ps)."
        )
    if not stale:
        click.echo("No stdio servers of yours are known to run an old build.")
        return
    click.echo(f"{len(stale)} stdio server(s) of yours run an old build:")
    for s in stale:
        _print_server(s)
    if unread:
        click.echo(f"Claims not known: {unread}")
    click.echo(
        "Stopping one cuts its session off from labctl until it reconnects, and "
        "cuts off a tool call in progress: a power cycle can leave the board "
        "off, a relay can stay switched, and a card being written is left "
        "incomplete. If one may be running, check that board afterwards."
    )
    if unread or any(s.claims for s in stale):
        click.echo(
            "Its claims are not released at once: each lasts until the time "
            "shown, and the reconnected session is a new claimant. To free a "
            "board sooner: labctl force-release <sbc> -r REASON."
        )
    _confirm_or_require_yes(
        yes, f"Stop {len(stale)} server(s)?", "stops labctl MCP servers"
    )
    failed = False
    for s in stale:
        outcome = mcp_processes.stop_server(s)
        boards = ", ".join(c.sbc_name for c in s.claims)
        held = f" (claims left to expire: {boards})" if boards else ""
        if outcome == "stopped":
            click.echo(f"Stopped {s.pid}{held}")
        elif outcome == "gone":
            click.echo(f"{s.pid} had already exited")
        else:
            failed = True
            click.echo(f"Not stopped: {s.pid}: {outcome}", err=True)
    if failed:
        sys.exit(1)


def _mcp_check(
    http_port: int | None, host: str, cert: str | None = None, key: str | None = None
) -> None:
    """`labctl mcp --check`: report what the server would require or refuse.

    Prints ``auth: required|none|n/a`` and the config file loaded, plus the
    server's startup warnings. Exit 1 when a config file it would read
    can't be parsed (reported first: it explains any refusal), or when the
    server would refuse to start. Uses the server's own config resolution
    (the environment `mcp_cmd` just exported), not the CLI's earlier load.
    """
    from labctl.mcp_server import (
        McpStartupError,
        _get_config,
        check_http_startup,
        check_stdio_startup,
        http_tls_files,
    )

    config = _get_config()
    if config.load_errors:
        # A server started like this would not get the configuration
        # intended. Says "as <user>": the service may run as someone else
        # (labctl) who can read what this user can't.
        import getpass

        denied = config.load_denied
        raise click.ClickException(
            f"config not loaded (as user {getpass.getuser()}): "
            + "; ".join(config.load_errors)
            + (
                ". The HTTP server would refuse to start"
                if http_port
                else (
                    f". It would use {config.source_path} instead"
                    if config.source_path
                    else ". It would run on built-in defaults: no auth users, "
                    "no host file access, default database"
                )
            )
            + (
                ". To check what the service sees, run this as its user "
                "(e.g. sudo -u labctl)."
                if denied
                else "."
            )
        )
    tls = None
    if http_port:
        try:
            tls = http_tls_files(config, cert, key)
            required, _ = check_http_startup(host, config, tls)
        except McpStartupError as e:
            raise click.ClickException(f"refused: {e}") from e
    else:
        required = None
        check_stdio_startup(config)
    source = config.source_path or "none found, using built-in defaults"
    if required is None:
        click.echo("auth: n/a (stdio transport: no HTTP checks apply)")
    elif required:
        click.echo(
            f"auth: required (HTTP on {host}:{http_port}; clients must send "
            "'Authorization: Bearer <api_key>')"
        )
    else:
        click.echo(
            f"auth: none (HTTP on {host}:{http_port}, loopback only; "
            "auth.enabled is false)"
        )
    if http_port:
        click.echo(f"tls: {tls[0]}" if tls else "tls: off (plain HTTP)")
        click.echo(
            f"uploads: PUT /images/<name> into {config.mcp.upload_dir} "
            f"(max {config.mcp.max_upload_mb} MiB)"
            if config.mcp.upload_dir
            else "uploads: off (mcp.upload_dir is not set)"
        )
    click.echo(f"config: {source}")


# --- Web Server ---


@main.command("web")
@click.option(
    "--host", "-h", default="127.0.0.1", help="Host to bind to (default: 127.0.0.1)"
)
@click.option(
    "--port", "-p", type=int, default=5000, help="Port to bind to (default: 5000)"
)
@click.option("--debug", is_flag=True, help="Enable debug mode")
@click.option(
    "--cert",
    type=click.Path(exists=True),
    default=None,
    help="Path to SSL certificate file (PEM format; default: web.cert_file)",
)
@click.option(
    "--key",
    type=click.Path(exists=True),
    default=None,
    help="Path to SSL private key file (PEM format; default: web.key_file)",
)
@click.pass_context
def web_cmd(
    ctx: click.Context,
    host: str,
    port: int,
    debug: bool,
    cert: str | None,
    key: str | None,
) -> None:
    """Start the web dashboard server."""
    try:
        from labctl.web import create_app
    except ModuleNotFoundError as e:
        # Flask comes with the [web] extra.
        if not is_missing(e, "flask"):
            raise
        raise click.ClickException(missing_extra_message("web")) from e

    config: Config = ctx.obj["config"]
    if config.load_errors:
        # Not just -c (checked in main): a broken file in the search order
        # would otherwise serve on another file's or built-in settings,
        # e.g. with auth.enabled off.
        raise click.ClickException(
            "Refusing to start the web server: config not loaded ("
            + "; ".join(config.load_errors)
            + ")"
            + (
                ". Pass -c with a config you can read, or join the labctl group."
                if config.load_denied
                else ""
            )
        )
    from labctl.core.database import DatabaseRefusedError

    try:
        app = create_app(config)
    except DatabaseRefusedError as e:
        raise click.ClickException(str(e)) from e

    # Resolve SSL: CLI flags take precedence, then config file
    ssl_cert = cert or config.web.cert_file or None
    ssl_key = key or config.web.key_file or None

    if bool(ssl_cert) != bool(ssl_key):
        click.echo("Error: Both --cert and --key are required for SSL.", err=True)
        ctx.exit(1)

    ssl_context = (ssl_cert, ssl_key) if ssl_cert and ssl_key else None
    scheme = "https" if ssl_context else "http"

    click.echo("Starting Lab Controller web server...")
    click.echo(f"Dashboard: {scheme}://{host}:{port}/")
    click.echo(f"API:       {scheme}://{host}:{port}/api/")
    click.echo("Press Ctrl+C to stop")

    app.run(host=host, port=port, debug=debug, ssl_context=ssl_context)


# --- Boot Test ---


@main.command("boot-test")
@destructive_command("Run a boot test (repeated power cycles)")
@claim_checked()
@click.argument("sbc_name")
@click.option(
    "--image",
    "-i",
    type=click.Path(exists=True),
    help="Image file to deploy before testing",
)
@click.option(
    "--dest",
    "-d",
    help="Destination filename on SD card (required with --image)",
)
@click.option(
    "--partition",
    "-p",
    type=int,
    default=1,
    help="Partition number for deploy (default: 1)",
)
@click.option(
    "--expect",
    "-e",
    "expect_pattern",
    required=True,
    help="Regex pattern that indicates successful boot",
)
@click.option(
    "--runs",
    "-r",
    type=int,
    default=10,
    help="Number of boot cycles (default: 10)",
)
@click.option(
    "--timeout",
    "-t",
    type=float,
    default=30.0,
    help="Seconds to wait per boot (default: 30)",
)
@click.option(
    "--output-dir",
    "-o",
    type=click.Path(),
    help="Save per-run output to this directory",
)
@click.option(
    "--no-deploy",
    is_flag=True,
    help="Skip deploy, test current SD card contents",
)
@click.option(
    "--stop-on-failure",
    is_flag=True,
    help="Stop at the first failed run and leave the SBC as it is",
)
@click.pass_context
def boot_test_cmd(
    ctx: click.Context,
    sbc_name: str,
    image: str | None,
    dest: str | None,
    partition: int,
    expect_pattern: str,
    runs: int,
    timeout: float,
    output_dir: str | None,
    no_deploy: bool,
    stop_on_failure: bool,
) -> None:
    """Automated boot reliability testing.

    Copies --image to --dest on the SD card (both required unless
    --no-deploy; the SBC is powered off first, and nothing is deployed if
    it can't be), then power-cycles the SBC --runs times, counting the
    boots whose serial output matches --expect within --timeout. Each
    cycle waits the largest stored cycle delay (`edit --cycle-delay`)
    among the boards on the SBC's plug outlet, a board without one
    counting as 3 s, between off and on, and sets the pre_power relays
    first. A claim you hold on the SBC is kept alive while the test runs;
    the test stops (exit 1) before a run once that claim is lost or
    another user claims the SBC or a board sharing its hardware (claims
    overridden with --override-claim at the start don't count). With
    --stop-on-failure it also stops after a run that fails (exit 1, also
    when that was the last run), and
    doesn't touch the SBC's power again, so an OS it fell back to keeps
    running.

    \b
    Examples:
      labctl boot-test pi-5-1 -i slmos.bin -d kernel_2712.img -p 1 -e "slmos>" -r 10
      labctl boot-test pi-5-1 --no-deploy -e "slmos>" -r 5 -t 30
      labctl boot-test pi-5-1 -i slmos.bin -d kernel_2712.img -e "slmos>" -o /tmp/results/
    """  # noqa: E501

    from labctl.core.audit import Target
    from labctl.serial.boot_test import OffTime, run_boot_test

    manager = _get_manager(ctx)

    sbc = manager.get_sbc_by_name(sbc_name)
    if not sbc:
        click.echo(f"Error: SBC '{sbc_name}' not found", err=True)
        sys.exit(1)

    # Validate serial console
    if not sbc.console_port or not sbc.console_port.tcp_port:
        click.echo(
            f"Error: SBC '{sbc_name}' has no console port with TCP configured",
            err=True,
        )
        sys.exit(1)

    # Validate power control
    if not sbc.power_plug:
        click.echo(
            f"Error: SBC '{sbc_name}' has no power plug assigned",
            err=True,
        )
        sys.exit(1)

    # Validate deploy args
    if not no_deploy:
        if not image:
            click.echo("Error: --image is required (or use --no-deploy)", err=True)
            sys.exit(1)
        if not dest:
            click.echo("Error: --dest is required with --image", err=True)
            sys.exit(1)

    # Every run power-cycles through the pre_power relays and waits the
    # board's cycle delay: check both before deploying anything.
    cycle_delay = _reboot_cycle_delay(manager, sbc)
    from labctl.actuators.runtime import ActuationError, check_power_on

    try:
        check_power_on(manager, sbc)
    except ActuationError as e:
        click.echo(f"Error: {e}. Nothing changed.", err=True)
        sys.exit(1)

    # Build deploy function
    deploy_fn = None
    if not no_deploy and image and dest:

        def _deploy():
            from labctl.sdwire.controller import SDWireController
            from labctl.sdwire.power_guard import deploy_to_card

            if not sbc.sdwire:
                raise RuntimeError(f"No SDWire assigned to '{sbc_name}'")

            ctrl = SDWireController(
                sbc.sdwire.serial_number, sbc.sdwire.device_type, sbc=sbc, db=manager.db
            )

            # The card must not leave a running board (bus contention):
            # the board is switched off first, and nothing is deployed if
            # that fails. The first run powers it back on.
            click.echo("Deploying image...")
            deploy_to_card(
                manager,
                sbc,
                ctrl,
                lambda: ctrl.update_files(partition, [(image, dest)]),
            )
            click.echo(f"Deployed {image} -> {dest}")

        deploy_fn = _deploy

    # Build power cycle function
    off_time = OffTime()
    from labctl.actuators.runtime import ActuationError, power_cycle_with_bindings

    def power_cycle_fn():
        from labctl.power import PowerController

        power_ctrl = PowerController.from_plug(sbc.power_plug)
        off_time.controller = power_ctrl
        try:
            ok = power_cycle_with_bindings(
                manager, sbc, power_ctrl, cycle_delay, sleep_fn=off_time
            )
        except ActuationError as e:
            # Recorded as a failed run, like a plug failure.
            raise RuntimeError(str(e)) from e
        if not ok:
            raise RuntimeError(f"power_on failed on {sbc_name!r}")

    # Progress callback
    def progress(run_num, total, run_result):
        status = "PASS" if run_result.passed else "FAIL"
        click.echo(
            f"Run {run_num:2d}/{total}: {status} "
            f"({run_result.elapsed_seconds:.1f}s)"
        )

    click.echo(
        f"Boot test: {sbc_name}, {runs} runs, "
        f"pattern='{expect_pattern}', timeout={timeout}s"
    )
    click.echo("")

    # The test can outlast the user's claim on the board: keep it alive,
    # and stop between runs once it is lost or someone else claims the
    # board. Claims overridden to start (--override-claim) don't stop it;
    # one taken after the start does.
    from labctl.core.claim_keepalive import ClaimKeepalive

    keepalive = ClaimKeepalive(
        manager,
        sbc_name,
        _cli_claim_actor(),
        enabled=ctx.obj["config"].claims.enabled,
        allowed_claim_ids=ctx.obj.get("overridden_claims", ()),
    )

    try:
        keepalive.start()
        try:
            with _hangup_as_interrupt():
                result = run_boot_test(
                    sbc_name=sbc_name,
                    expect_pattern=expect_pattern,
                    tcp_host="localhost",
                    tcp_port=sbc.console_port.tcp_port,
                    power_cycle_fn=power_cycle_fn,
                    runs=runs,
                    timeout=timeout,
                    deploy_fn=deploy_fn,
                    image=image,
                    dest=dest,
                    partition=partition,
                    output_dir=output_dir,
                    progress_fn=progress,
                    before_run_fn=keepalive.checkpoint,
                    stop_on_failure=stop_on_failure,
                    off_time=off_time,
                    target=Target(manager.db, sbc),
                )
        except KeyboardInterrupt as e:
            # Ctrl-C, SIGTERM or SIGHUP while the deploy wrote the card:
            # report what became of the writer (#71).
            if getattr(e, "card_write_error", None) is None:
                raise
            raise e.card_write_error from e

        click.echo("")
        click.echo(result.format_summary())
        if result.stopped_reason or (stop_on_failure and result.failed_count):
            sys.exit(1)

    except RuntimeError as e:
        click.echo(f"\nError: {e}", err=True)
        if not getattr(e, "writer_stopped", True):
            # The deploy's flush may still be writing the card (#71).
            _wait_for_card_writer(e, keepalive, sbc_name)
        sys.exit(1)
    finally:
        keepalive.stop()


# --- Health Check Commands ---


@main.command("health-check")
@click.option(
    "--type",
    "-t",
    "check_type",
    type=click.Choice(["ping", "serial", "power", "all"]),
    default="all",
    help="Type of health check to run (default: all)",
)
@click.option("--sbc", "-s", "sbc_name", help="Check only this SBC")
@click.option("--update", "-u", is_flag=True, help="Update SBC status in database")
@click.option("--verbose", "-v", is_flag=True, help="Show detailed check results")
@click.pass_context
def health_check_cmd(
    ctx: click.Context,
    check_type: str,
    sbc_name: str | None,
    update: bool,
    verbose: bool,
) -> None:
    """Run health checks on SBCs.

    Performs ping, serial, and power checks to verify SBC health.
    Results are displayed in a table format.

    \b
    Examples:
      labctl health-check              # Check all SBCs
      labctl health-check --sbc pi4    # Check single SBC
      labctl health-check -t ping      # Ping check only
      labctl health-check -u           # Update status in database
    """
    from labctl.health import CheckType, HealthChecker, format_check_table

    manager = _get_manager(ctx)
    config: Config = ctx.obj["config"]

    # Create health checker
    checker = HealthChecker(
        ping_timeout=config.health.ping_timeout,
        serial_timeout=config.health.serial_timeout,
    )

    # Determine which checks to run
    if check_type == "all":
        types = [CheckType.PING, CheckType.SERIAL, CheckType.POWER]
    else:
        types = [CheckType(check_type)]

    # Get SBCs to check
    if sbc_name:
        sbc = manager.get_sbc_by_name(sbc_name)
        if not sbc:
            click.echo(f"Error: SBC '{sbc_name}' not found", err=True)
            sys.exit(1)
        sbcs = [sbc]
    else:
        sbcs = manager.list_sbcs()

    if not sbcs:
        click.echo("No SBCs found.")
        return

    click.echo(f"Running health checks on {len(sbcs)} SBC(s)...\n")

    # Run checks
    results = checker.check_all(sbcs, types)

    # Display results
    click.echo(format_check_table(results, show_details=verbose))

    # Update status if requested
    if update:
        updated = 0
        for sbc_name_key, summary in results.items():
            if summary.recommended_status:
                sbc = manager.get_sbc_by_name(sbc_name_key)
                if sbc and sbc.status != summary.recommended_status:
                    # Build details
                    details_parts = []
                    if summary.ping_result:
                        details_parts.append(summary.ping_result.message)
                    if summary.serial_result:
                        details_parts.append(summary.serial_result.message)
                    details = "; ".join(details_parts) if details_parts else None
                    manager.record_status(sbc.id, summary.recommended_status, details)
                    updated += 1
        if updated > 0:
            click.echo(f"\nUpdated status for {updated} SBC(s)")


@main.command("monitor")
@click.option(
    "--interval",
    "-i",
    type=int,
    default=None,
    help=(
        "Ping/serial check interval in seconds (default: health.check_interval)."
        " Power probes run every health.power_check_interval."
    ),
)
@click.option(
    "--no-update",
    is_flag=True,
    help="Don't update SBC status in database",
)
@click.option(
    "--no-alerts",
    is_flag=True,
    help="Don't trigger alerts on status changes",
)
@click.option(
    "--no-power-sampling",
    is_flag=True,
    help="Don't run the power poller (power_sampling.enabled: false does too)",
)
@click.pass_context
def monitor_cmd(
    ctx: click.Context,
    interval: int | None,
    no_update: bool,
    no_alerts: bool,
    no_power_sampling: bool,
) -> None:
    """Start the monitoring daemon.

    Runs periodic health checks on all SBCs and triggers alerts
    when status changes occur. On start it returns unbound and released
    relay channels to their default state (asserted bindings, e.g. a
    recovery strap mid-flash, are left alone). At start and then hourly it
    deletes status history older than health.status_retention_days.

    It also runs the power poller (#94): every board whose plug outlet
    meters power is sampled (power_sampling in the config), for MCP
    power_samples. Only one monitor samples at a time: a second one's
    poller waits.

    Press Ctrl+C to stop.

    \b
    Examples:
      labctl monitor                   # Start with default interval
      labctl monitor -i 30             # Check every 30 seconds
      labctl monitor --no-alerts       # Disable alerting
    """
    from labctl.core import audit
    from labctl.health import (
        AlertManager,
        ConsoleAlertHandler,
        HealthChecker,
        LogAlertHandler,
        MonitorDaemon,
    )

    # What the daemon does on its own (relay safe-drive at start) is the
    # daemon's, not a CLI user's.
    audit.set_context(actor="daemon:monitor", source="daemon")

    manager = _get_manager(ctx)
    config: Config = ctx.obj["config"]

    # Use interval from args or config
    check_interval = interval or config.health.check_interval

    # Create health checker
    checker = HealthChecker(
        ping_timeout=config.health.ping_timeout,
        serial_timeout=config.health.serial_timeout,
    )

    # Create alert manager
    alert_manager = AlertManager()
    if not no_alerts:
        # Add console handler for immediate feedback
        alert_manager.add_handler(ConsoleAlertHandler())
        # Add log file handler
        alert_manager.add_handler(LogAlertHandler(config.health.alert_log_path))

    power_poller = None
    if config.power_sampling.enabled and not no_power_sampling:
        from labctl.power.poller import PowerPoller

        power_poller = PowerPoller(manager, config.power_sampling)

    # Create and start daemon
    daemon = MonitorDaemon(
        manager=manager,
        checker=checker,
        alert_manager=alert_manager,
        interval=check_interval,
        power_check_interval=config.health.power_check_interval,
        min_sleep_seconds=config.health.min_sleep_seconds,
        update_status=not no_update,
        alert_on_offline=config.health.alert_on_offline,
        alert_on_power_change=config.health.alert_on_power_change,
        status_retention_days=config.health.status_retention_days,
        power_poller=power_poller,
    )

    sampling = (
        f", power sampling every {config.power_sampling.sample_interval_seconds:g}s"
        if power_poller
        else ", no power sampling"
    )
    click.echo(
        f"Starting monitor daemon "
        f"(fast: {check_interval}s, power: {config.health.power_check_interval}s"
        f"{sampling})"
    )
    click.echo("Press Ctrl+C to stop\n")

    try:
        daemon.start()
    except KeyboardInterrupt:
        pass
    finally:
        alert_manager.close()
        click.echo("\nMonitor stopped")


# --- Shell Completion ---


@main.group("services")
def services_group() -> None:
    """Check the systemd services labctl depends on."""
    pass


@services_group.command("status")
@click.option(
    "--unit",
    "extra_units",
    multiple=True,
    help="Additional systemd unit to check (may be repeated)",
)
@click.option(
    "-v",
    "--verbose",
    is_flag=True,
    help="Show recent error log lines even for healthy services",
)
def services_status_cmd(extra_units: tuple[str, ...], verbose: bool) -> None:
    """Show status of labctl's services plus ser2net.

    Queries the following units by default:

      labctl-monitor  labctl-mcp  labctl-web  ser2net

    Reports ActiveState/SubState, uptime, systemd restart counter, and
    recent error-level journal lines when a unit is unhealthy or has
    restarted. Exits with code 1 if any unit is not active/running.
    """
    from labctl.services import DEFAULT_UNITS, check_all

    units = DEFAULT_UNITS + tuple(extra_units)
    statuses = check_all(units)

    click.echo(
        f"{'UNIT':<20} {'STATE':<10} {'SUB':<10} {'UPTIME':<10} {'RESTARTS':<10} NOTES"
    )
    click.echo("-" * 80)
    any_unhealthy = False
    for s in statuses:
        if s.error:
            note = s.error
            state_color = "red"
            any_unhealthy = True
        elif s.active_state == "failed":
            note = f"last result: {s.result or '-'}"
            state_color = "red"
            any_unhealthy = True
        elif not s.healthy:
            note = f"sub={s.sub_state}"
            state_color = "yellow"
            any_unhealthy = True
        else:
            note = "-"
            state_color = "green"

        click.echo(
            f"{s.unit:<20} "
            f"{click.style(s.active_state, fg=state_color):<10} "
            f"{s.sub_state:<10} "
            f"{s.uptime_str():<10} "
            f"{s.n_restarts:<10} "
            f"{note}"
        )

        if s.recent_errors and (verbose or not s.healthy or s.n_restarts > 0):
            for line in s.recent_errors:
                click.echo(f"    {line}")

    if any_unhealthy:
        sys.exit(1)


@main.group("activity")
def activity_group() -> None:
    """View the activity stream — every state-changing action."""
    pass


def _parse_since(since: str) -> str:
    """Parse a relative time spec like "5m", "2h", "1d" into an ISO timestamp.

    Returns the stored-time text (UTC, #63) to compare ``logged_at`` with.
    Raises click.BadParameter on malformed input.
    """
    from datetime import timedelta

    since = since.strip().lower()
    if not since:
        raise click.BadParameter("--since cannot be empty")
    unit = since[-1]
    units = {"s": "seconds", "m": "minutes", "h": "hours", "d": "days"}
    if unit not in units:
        raise click.BadParameter(f"Unknown unit '{unit}'. Use Ns, Nm, Nh, or Nd.")
    try:
        n = int(since[:-1])
    except ValueError as e:
        raise click.BadParameter(f"Invalid number: {since[:-1]}") from e
    cutoff = timeutil.now() - timedelta(**{units[unit]: n})
    return timeutil.to_db_ms(cutoff)


def _compact_actor(actor: str) -> str:
    """Return the source-kind portion of an actor (left of the first colon).

    Examples:
        "cli:labctl"               -> "cli"
        "mcp-stdio:4008429-..."   -> "mcp-stdio"
        "daemon:monitor"           -> "daemon"
        "internal"                 -> "internal"
    """
    return actor.split(":", 1)[0]


def _compact_details(raw, *, limit: int = 25) -> str | None:
    """Return a short, human-friendly summary of an audit details blob.

    Most rows store JSON like ``{"message":"Updated SBC: pi-5-1"}`` —
    we want to show the message body, not the envelope. Falls back to
    the raw string for non-JSON or non-dict payloads. Truncates to
    ``limit`` characters with a trailing ellipsis.
    """
    if not raw:
        return None
    text = raw
    try:
        import json

        data = json.loads(raw)
        if isinstance(data, dict):
            for key in ("message", "error"):
                value = data.get(key)
                if isinstance(value, str):
                    text = value
                    break
            else:
                text = ", ".join(f"{k}={v}" for k, v in data.items())
    except (ValueError, TypeError):
        pass
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    return text


def _format_activity_row(row, *, compact: bool = False) -> str:
    """Render a single audit_log row as a colored line.

    ``compact=True`` shows the agent's name (cut to 12 characters) or
    else the actor's source-kind (left of the colon), and truncates the
    details payload to 25 characters,
    used by the at-a-glance tail in ``labctl status``. The full-detail
    layout is preserved for ``labctl activity tail``.
    """
    # Stored in UTC; shown in local time with the zone (#63).
    ts = timeutil.db_local(row["logged_at"], "%Y-%m-%d %H:%M:%S %Z")
    actor = row["actor"] or "internal"
    agent = row["agent"] if "agent" in row.keys() else None
    action = row["action"] or ""
    target = row["entity_name"] or "-"
    result = row["result"] or "ok"
    result_color = {
        "ok": "green",
        "error": "red",
        "forbidden": "yellow",
        "interrupted": "magenta",
    }.get(result, "white")

    if compact:
        actor_display = agent[:12] if agent else _compact_actor(actor)
        actor_width = 12
        details_text = _compact_details(row["details"])
    else:
        actor_display = f"{agent} ({actor})" if agent else actor
        actor_width = 32
        details_text = row["details"]

    line = (
        f"{ts}  "
        f"{click.style(actor_display, fg='cyan'):<{actor_width}} "
        f"{action:<24} "
        f"{target:<20} "
        f"{click.style(result, fg=result_color)}"
    )
    if details_text:
        line += f"  {details_text}"
    return line


def _activity_query_clauses(
    sbc_filter: str | None,
    actor_filter: str | None,
    source_filter: str | None,
    result_filter: str | None,
    since: str | None,
    agent_filter: str | None = None,
) -> tuple[list[str], list]:
    where: list[str] = []
    params: list = []
    if sbc_filter:
        where.append("entity_name = ?")
        params.append(sbc_filter)
    if actor_filter:
        where.append("actor = ?")
        params.append(actor_filter)
    if source_filter:
        where.append("source = ?")
        params.append(source_filter)
    if result_filter:
        where.append("result = ?")
        params.append(result_filter)
    if agent_filter:
        where.append("agent = ?")
        params.append(agent_filter)
    if since:
        where.append("logged_at >= ?")
        params.append(_parse_since(since))
    return where, params


@activity_group.command("tail")
@click.option("--sbc", "sbc_filter", help="Filter to a single SBC name")
@click.option("--actor", "actor_filter", help="Filter to one actor (exact match)")
@click.option(
    "--agent", "agent_filter", help="Filter to one MCP agent name (exact match)"
)
@click.option(
    "--source",
    "source_filter",
    type=click.Choice(["cli", "mcp", "api", "web", "daemon", "internal"]),
    help="Filter to one source",
)
@click.option(
    "--result",
    "result_filter",
    type=click.Choice(["ok", "error", "forbidden", "interrupted"]),
    help="Filter to one result",
)
@click.option(
    "--since",
    help="Only show events since this relative time (e.g., 5m, 2h, 1d)",
)
@click.option(
    "-n",
    "--limit",
    type=int,
    default=50,
    help="Maximum number of events to show (default: 50)",
)
@click.option(
    "-f",
    "--follow",
    is_flag=True,
    help="Stream new events as they arrive (polls the database every 500ms)",
)
@click.pass_context
def activity_tail_cmd(
    ctx: click.Context,
    sbc_filter: str | None,
    actor_filter: str | None,
    agent_filter: str | None,
    source_filter: str | None,
    result_filter: str | None,
    since: str | None,
    limit: int,
    follow: bool,
) -> None:
    """Show recent activity events.

    Events are returned in chronological order (oldest shown first).
    Use `--follow` to stream new events live; poll the DB directly so
    this works whether or not the web service is running.
    """
    manager = _get_manager(ctx)

    where, params = _activity_query_clauses(
        sbc_filter, actor_filter, source_filter, result_filter, since, agent_filter
    )

    sql = "SELECT * FROM audit_log"  # without agent before v13
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY id DESC LIMIT ?"
    params_initial = list(params) + [limit]

    rows = manager.db.execute(sql, tuple(params_initial))
    if not rows and not follow:
        click.echo("(no events)")
        return

    last_id = 0
    for row in reversed(rows):
        click.echo(_format_activity_row(row))
        last_id = max(last_id, row["id"])

    if not follow:
        return

    # Follow mode: poll for new rows every 500ms.
    follow_sql = "SELECT * FROM audit_log WHERE id > ?"
    follow_where = list(where)
    follow_params_base = list(params)
    if follow_where:
        follow_sql += " AND " + " AND ".join(follow_where)
    follow_sql += " ORDER BY id ASC LIMIT 500"

    import time

    try:
        while True:
            time.sleep(0.5)
            new_rows = manager.db.execute(
                follow_sql, tuple([last_id] + follow_params_base)
            )
            for row in new_rows:
                click.echo(_format_activity_row(row))
                last_id = row["id"]
    except KeyboardInterrupt:
        pass


@activity_group.command("export")
@click.option("--sbc", "sbc_filter", help="Filter to a single SBC name")
@click.option("--actor", "actor_filter", help="Filter to one actor (exact match)")
@click.option(
    "--agent", "agent_filter", help="Filter to one MCP agent name (exact match)"
)
@click.option(
    "--source",
    "source_filter",
    type=click.Choice(["cli", "mcp", "api", "web", "daemon", "internal"]),
    help="Filter to one source",
)
@click.option(
    "--result",
    "result_filter",
    type=click.Choice(["ok", "error", "forbidden", "interrupted"]),
    help="Filter to one result",
)
@click.option(
    "--since",
    help="Only export events since this relative time (e.g., 5m, 2h, 1d)",
)
@click.option(
    "-n",
    "--limit",
    type=int,
    default=1000,
    help="Maximum number of events to export (default: 1000)",
)
@click.option(
    "--format",
    "export_format",
    type=click.Choice(["ndjson"]),
    default="ndjson",
    show_default=True,
    help="Export format",
)
@click.pass_context
def activity_export_cmd(
    ctx: click.Context,
    sbc_filter: str | None,
    actor_filter: str | None,
    agent_filter: str | None,
    source_filter: str | None,
    result_filter: str | None,
    since: str | None,
    limit: int,
    export_format: str,
) -> None:
    """Export activity events for downstream processing."""
    manager = _get_manager(ctx)
    events = audit.query_events(
        manager.db,
        limit=limit,
        sbc=sbc_filter,
        actor=actor_filter,
        source=source_filter,
        result=result_filter,
        since=_parse_since(since) if since else None,
        order_desc=False,
        agent=agent_filter,
    )
    if export_format == "ndjson":
        for event in events:
            click.echo(json.dumps(event, separators=(",", ":")))


@main.group("skill")
def skill_group() -> None:
    """Install the Claude Code skills that ship with labctl.

    A skill is installed for one project (``<dir>/.claude/skills/``, the
    current directory by default) or for all your projects (``--user``,
    ``~/.claude/skills/``). Claude Code picks it up in its next session.
    """


def _skill_location(project: Path | None, user: bool):
    if user and project is not None:
        raise click.UsageError("use --project or --user, not both")
    return {"project": project, "user": user}


_skill_project_option = click.option(
    "--project",
    "-p",
    type=click.Path(file_okay=False, path_type=Path),
    default=None,
    help="Project directory (default: the current directory)",
)
_skill_user_option = click.option(
    "--user", is_flag=True, help="For all your projects (~/.claude/skills)"
)


@skill_group.command("list")
@_skill_project_option
def skill_list_cmd(project: Path | None) -> None:
    """List the bundled skills and where each is installed."""
    from labctl import claude_skills

    for name in claude_skills.bundled():
        here = claude_skills.status(name, project=project)
        mine = claude_skills.status(name, user=True)
        click.echo(f"{name}: project {here}; user {mine}")


@skill_group.command("install")
@click.argument("name", default="deploy-and-test")
@_skill_project_option
@_skill_user_option
@click.option(
    "--force",
    is_flag=True,
    help="Replace labctl's copy even if edited (never a project's own skill)",
)
@click.option(
    "--with-config",
    is_flag=True,
    help="Also write an example .claude/deploy-config.json if there is none",
)
def skill_install_cmd(
    name: str, project: Path | None, user: bool, force: bool, with_config: bool
) -> None:
    """Install a bundled skill (default: deploy-and-test)."""
    from labctl import claude_skills

    where = _skill_location(project, user)
    if with_config and (user or name != "deploy-and-test"):
        raise click.UsageError(
            "--with-config writes a project's .claude/deploy-config.json for "
            "deploy-and-test; run it in the project, without --user"
        )
    try:
        outcome = claude_skills.install(name, force=force, **where)
    except (claude_skills.SkillError, OSError) as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)
    verb = {
        "installed": "Installed",
        "updated": "Updated",
        "unchanged": "Already current:",
    }[outcome.status]
    click.echo(f"{verb} {outcome.path}")
    if name != "deploy-and-test":
        return
    if user:
        click.echo(
            "Each project using it needs .claude/deploy-config.json (see the "
            "skill, or run `labctl skill install --with-config` there)."
        )
        return
    base = project or Path.cwd()
    config_path = claude_skills.deploy_config_path(base)
    written = None
    if with_config:
        try:
            written = claude_skills.write_deploy_config_template(base)
        except (claude_skills.SkillError, OSError) as e:
            click.echo(f"Error: {e}", err=True)
            sys.exit(1)
    if written:
        click.echo(f"Wrote an example {written}: edit it for your boards.")
    elif config_path.exists():
        click.echo(f"Using {config_path}.")
    else:
        click.echo(
            f"The skill reads per-board settings from {config_path} (not "
            "there yet). Write an example with --with-config, or give it:\n"
            + json.dumps(claude_skills.DEPLOY_CONFIG_EXAMPLE, indent=2)
        )
    click.echo("It also needs the labctl MCP server connected in that project.")


@skill_group.command("uninstall")
@click.argument("name", default="deploy-and-test")
@_skill_project_option
@_skill_user_option
@click.option(
    "--force",
    is_flag=True,
    help="Remove labctl's copy even if edited (never a project's own skill)",
)
def skill_uninstall_cmd(
    name: str, project: Path | None, user: bool, force: bool
) -> None:
    """Remove an installed skill."""
    from labctl import claude_skills

    where = _skill_location(project, user)
    try:
        outcome = claude_skills.uninstall(name, force=force, **where)
    except (claude_skills.SkillError, OSError) as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)
    if outcome.status == "absent":
        click.echo(f"Not installed: {outcome.path}")
    else:
        click.echo(f"Removed {outcome.path}")


@main.command("completion")
@click.argument("shell", type=click.Choice(["bash", "zsh", "fish"]))
def completion_cmd(shell: str) -> None:
    """Generate shell completion script.

    To enable completion, add to your shell config:

    \b
    Bash (~/.bashrc):
      eval "$(labctl completion bash)"

    \b
    Zsh (~/.zshrc):
      eval "$(labctl completion zsh)"

    \b
    Fish (~/.config/fish/completions/labctl.fish):
      labctl completion fish > ~/.config/fish/completions/labctl.fish
    """
    import os

    # Click uses environment variables for completion
    shell_complete = {
        "bash": "_LABCTL_COMPLETE=bash_source",
        "zsh": "_LABCTL_COMPLETE=zsh_source",
        "fish": "_LABCTL_COMPLETE=fish_source",
    }

    env_var = shell_complete[shell]
    var_name, var_value = env_var.split("=")

    # Generate completion script by running labctl with the completion env var
    env = os.environ.copy()
    env[var_name] = var_value

    result = subprocess.run(
        ["labctl"],
        env=env,
        capture_output=True,
        text=True,
    )
    click.echo(result.stdout)


# --- User Management ---


def _werkzeug_security():
    """werkzeug's password hashing (werkzeug comes with Flask, in the [web]
    extra), or a one-line error naming the extra."""
    try:
        from werkzeug import security
    except ModuleNotFoundError as e:
        if not is_missing(e, "werkzeug"):
            raise
        raise click.ClickException(
            missing_extra_message("web", what="Password hashing (werkzeug)")
        ) from e
    return security


@main.group("user")
def user_group():
    """User management commands for authentication."""
    pass


@user_group.command("hash-password")
def hash_password_cmd():
    """Generate a password hash for use in config (needs the web extra).

    Prompts for password input and outputs a werkzeug-compatible hash.
    """
    import getpass

    generate_password_hash = _werkzeug_security().generate_password_hash

    password = getpass.getpass("Password: ")
    if not password:
        click.echo("Error: empty password", err=True)
        raise SystemExit(1)
    confirm = getpass.getpass("Confirm: ")
    if password != confirm:
        click.echo("Error: passwords do not match", err=True)
        raise SystemExit(1)
    click.echo(generate_password_hash(password))


@user_group.command("generate-key")
def generate_key_cmd():
    """Generate a random API key."""
    import secrets

    click.echo(secrets.token_urlsafe(32))


@user_group.command("add")
@click.argument("username")
def user_add_cmd(username: str):
    """Print a ready-to-paste YAML snippet for a new user.

    The snippet has no role line, so the user is an operator; add
    `role: agent` for an AI agent's key. Needs werkzeug (web extra).

    Prompts for password, generates API key, outputs YAML.
    """
    import getpass
    import secrets

    generate_password_hash = _werkzeug_security().generate_password_hash

    password = getpass.getpass("Password: ")
    if not password:
        click.echo("Error: empty password", err=True)
        raise SystemExit(1)
    confirm = getpass.getpass("Confirm: ")
    if password != confirm:
        click.echo("Error: passwords do not match", err=True)
        raise SystemExit(1)

    pw_hash = generate_password_hash(password)
    api_key = secrets.token_urlsafe(32)

    click.echo("\n# Add this to your config.yaml under auth.users:")
    click.echo(f"    - username: {username}")
    click.echo(f'      password_hash: "{pw_hash}"')
    click.echo(f'      api_key: "{api_key}"')


@user_group.command("verify")
@click.argument("username")
@click.pass_context
def user_verify_cmd(ctx: click.Context, username: str):
    """Verify a password against the config for a user."""
    import getpass

    check_password_hash = _werkzeug_security().check_password_hash

    config: Config = ctx.obj["config"]
    if not config.auth.enabled:
        click.echo("Warning: auth is not enabled in config", err=True)

    user = None
    for u in config.auth.users:
        if u.username == username:
            user = u
            break

    if not user:
        click.echo(f"Error: user '{username}' not found in config", err=True)
        raise SystemExit(1)

    password = getpass.getpass("Password: ")
    if check_password_hash(user.password_hash, password):
        click.echo("Password is correct.")
    else:
        click.echo("Password is incorrect.", err=True)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
