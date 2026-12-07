"""
Device custody (#84, #85): what labctl recorded about a board since a
holder's last claim on it.

The pure part: which activity counts, how an action is tied to a claim,
and how the custody block is laid out and kept small.
:meth:`labctl.core.manager.ResourceManager.get_custody` reads claims and
the activity log and builds the block with these.

Custody reports *recorded* activity only: labctl doesn't see changes made
over SSH to a board's own OS, direct ser2net connections, or the bench.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Optional

from labctl.core import timeutil
from labctl.core.models import Claim, ReleaseReason, SessionKind

#: How long activity events are kept: the claim sweep prunes older ones
#: (sweep_claims' default, not configurable). Custody can't see past it.
ACTIVITY_RETENTION_DAYS = 30

#: Activity that counts for custody (#84 §3), keyed on (action,
#: entity_type) because one name can mean two things (``release`` is both
#: a claim release and a binding release). The value is the label the
#: counts in ``actions_since`` use. Rows whose result is ``forbidden`` never
#: count (refused: nothing happened); ``ok``, ``error`` and ``interrupted``
#: do (the hardware may have changed part way).
#:
#: Not counted (CUSTODY_IGNORED_ACTIONS): the claim lifecycle (claims are
#: reported as holders), ``pre_power_apply`` (a side effect of the power
#: action already counted), ``safe_drive`` (daemon start-up, no board),
#: ``image_upload``/``image_delete`` (files on the host, not a board),
#: serial-adapter, SDWire and actuator inventory, creating or deleting a
#: board, and deleting an actuator (its bindings' removal is recorded per
#: board, as ``delete`` ``binding``). Reads and daemon health probes
#: record nothing. A test checks every action the code records is in
#: exactly one of the two, so a new one can't be missed silently.
CUSTODY_ACTIONS: dict[tuple[str, str], str] = {
    # Hardware: counted on the board and on boards sharing its hardware.
    ("power_on", "sbc"): "power_on",
    ("power_off", "sbc"): "power_off",
    ("power_cycle", "sbc"): "power_cycle",
    ("enter_recovery", "sbc"): "enter_recovery",
    ("exit_recovery", "sbc"): "exit_recovery",
    ("sdwire_to_host", "sbc"): "sdwire_to_host",
    ("sdwire_to_dut", "sbc"): "sdwire_to_dut",
    ("sdwire_update", "sbc"): "sdwire_update",
    ("flash_image", "sbc"): "flash_image",
    ("serial_send", "sbc"): "serial_send",
    # A write recorded against the port (serial.capture.port_target).
    ("serial_send", "serial_port"): "serial_send",
    ("boot_test", "sbc"): "boot_test",
    ("actuate", "binding"): "actuate",
    ("press", "binding"): "press",
    ("release", "binding"): "release_binding",
    ("actuator_set", "actuator_channel"): "actuator_set",
    # The board's labctl configuration: counted on the board itself only.
    ("update", "sbc"): "update_sbc",
    ("assign", "serial_port"): "assign_serial_port",
    ("remove", "serial_port"): "remove_serial_port",
    ("assign", "power_plug"): "assign_power_plug",
    ("remove", "power_plug"): "remove_power_plug",
    ("set", "network_address"): "set_network_address",
    ("remove", "network_address"): "remove_network_address",
    ("assign", "sdwire"): "sdwire_assign",
    ("remove", "sdwire"): "sdwire_unassign",
    ("create", "binding"): "bind",
    ("delete", "binding"): "unbind",
    ("create", "actuator_channel"): "actuator_channel_add",
}

#: The configuration entries of CUSTODY_ACTIONS. #84 §3 counts "a change
#: to the board's labctl configuration" and actions "on hardware it
#: shares": another board's address or name is neither, so these count
#: only for rows about the board itself.
CUSTODY_CONFIG_ACTIONS: frozenset[tuple[str, str]] = frozenset(
    {
        ("update", "sbc"),
        ("assign", "serial_port"),
        ("remove", "serial_port"),
        ("assign", "power_plug"),
        ("remove", "power_plug"),
        ("set", "network_address"),
        ("remove", "network_address"),
        ("assign", "sdwire"),
        ("remove", "sdwire"),
        ("create", "binding"),
        ("delete", "binding"),
        ("create", "actuator_channel"),
    }
)

#: Actions the code records that deliberately don't count (see above).
CUSTODY_IGNORED_ACTIONS: frozenset[tuple[str, str]] = frozenset(
    {
        ("claim", "sbc"),
        ("release", "sbc"),
        ("force_release", "sbc"),
        ("claim_expired", "sbc"),
        ("claim_renew", "sbc"),
        ("claim_refused", "sbc"),
        ("claim_override", "sbc"),
        ("release_request", "sbc"),
        ("session_lost", "sbc"),
        ("pre_power_apply", "binding"),
        ("safe_drive", "daemon"),
        ("image_upload", "image"),
        ("image_delete", "image"),
        ("create", "sbc"),
        ("delete", "sbc"),
        ("create", "serial_device"),
        ("update", "serial_device"),
        ("delete", "serial_device"),
        ("create", "sdwire_device"),
        ("delete", "sdwire_device"),
        ("create", "actuator"),
        ("delete", "actuator"),
    }
)

#: Ceiling of a compact block with activity (#84 §3: ~1.5 KB), in bytes of
#: ``json.dumps(block, separators=(",", ":"))``. That escapes non-ASCII
#: (up to 12 bytes a character), so it bounds any encoding of the block.
CUSTODY_COMPACT_MAX_BYTES = 1536
#: Holders a compact block lists at most; the rest are "+N more".
CUSTODY_COMPACT_MAX_HOLDERS = 5
#: A compact block without activity is shorter than this, warning included:
#: ``len(json.dumps(block))`` (#84 §3: "under ~200 characters").
CUSTODY_UNCHANGED_MAX_CHARS = 200
#: How a claim that ended without a statement reads (#84 §2).
CUSTODY_NO_STATEMENT_NOTE = "ended without a statement ({reason}); state unknown"


@dataclass(frozen=True)
class TextCaps:
    """Character caps for the texts of a custody block (None: as is)."""

    summary: Optional[int] = None
    functional_state: Optional[int] = None
    reason: Optional[int] = None
    agent_name: Optional[int] = None
    custody_id: Optional[int] = None
    actor: Optional[int] = None
    via: Optional[int] = None
    #: The functional_state a "not functional" warning quotes.
    warning_state: Optional[int] = None
    #: Count labels each actor keeps (the rest summed as ``other``).
    counts_kept: Optional[int] = None


#: The longest functional_state a "not functional" warning quotes, in any
#: mode (#84 §3); full mode has the whole text in the holder's statement.
WARNING_STATE_CHARS = 120
#: Full mode: everything as recorded, but for the warning's quote.
FULL_CAPS = TextCaps(warning_state=WARNING_STATE_CHARS)
#: Compact (#84 §3 sizes). agent_name isn't in #84's list; it is capped
#: too, so a long agent name can't grow the block. Identities (custody_id,
#: actor, via) are shown whole unless the block is still too big.
COMPACT_CAPS = TextCaps(
    summary=200,
    functional_state=120,
    reason=80,
    agent_name=80,
    warning_state=WARNING_STATE_CHARS,
)
# The last-resort shrink: every cap (identities from 128) times each factor
# in turn, until the block fits; at 0 every text is "…". Only reached by
# adversarial sizes (e.g. 200 four-byte characters in one summary).
_SHRINK_FACTORS = (0.5, 0.25, 0.1, 0.0)
_SHRINK_IDENTITY_BASE = 128
_SHRINK_COUNTS_KEPT = 3


def _shrunk(factor: float) -> TextCaps:
    base = COMPACT_CAPS

    def cap(value: int) -> int:
        return int(value * factor)

    return TextCaps(
        summary=cap(base.summary),
        functional_state=cap(base.functional_state),
        reason=cap(base.reason),
        agent_name=cap(base.agent_name),
        custody_id=cap(_SHRINK_IDENTITY_BASE),
        actor=cap(_SHRINK_IDENTITY_BASE),
        via=cap(_SHRINK_IDENTITY_BASE),
        warning_state=cap(base.warning_state),
        counts_kept=_SHRINK_COUNTS_KEPT,
    )


def truncate(text: Optional[str], cap: Optional[int]) -> Optional[str]:
    """``text`` cut to ``cap`` characters, the last an ellipsis (None:
    uncapped)."""
    if text is None or cap is None or len(text) <= cap:
        return text
    if cap <= 1:
        return "…"
    return text[: cap - 1] + "…"


def floor_ms(dt: datetime) -> datetime:
    """``dt`` cut to the millisecond, the precision activity is logged at."""
    return dt.replace(microsecond=dt.microsecond // 1000 * 1000)


def compact_size(block: dict) -> int:
    """A block's size as CUSTODY_COMPACT_MAX_BYTES measures it."""
    return len(json.dumps(block, separators=(",", ":")).encode("utf-8"))


# ---------------------------------------------------------------------------
# Claims: when they ended, who acted under them
# ---------------------------------------------------------------------------


def claim_end(claim: Claim, now: datetime) -> Optional[datetime]:
    """When ``claim`` stopped holding its board; None while it holds it.

    A claim that ran out ended at its deadline, not when a sweep got to it
    (``released_at`` of an expired or session-lost claim is the sweep's
    time, which may be much later, and claim_sbc sweeps the caller's own
    expired claim at the moment it claims again): activity in between was
    not under it. One past its deadline but not swept yet has ended too.
    """
    ends = []
    if claim.released_at is not None:
        ends.append(claim.released_at)
    if claim.expires_at is not None and (
        claim.released_at is not None or claim.expires_at < now
    ):
        ends.append(claim.expires_at)
    return min(ends) if ends else None


def claim_ended(claim: Claim, end: Optional[datetime]) -> str:
    """How ``claim`` ended: a ReleaseReason value, ``expired`` (past its
    deadline, not swept yet) or ``active``."""
    if claim.released_at is not None:
        # An unrecognized stored reason reads as an end without a statement.
        return (claim.release_reason or ReleaseReason.EXPIRED).value
    return "active" if end is None else ReleaseReason.EXPIRED.value


def _actor_identity(actor: str) -> tuple[Optional[str], Optional[str]]:
    """(user, CLI user) an activity-log actor names: ``api:<u>`` /
    ``web:<u>`` and an authenticated ``mcp-http:<pid>-<epoch>:<u>`` name
    user ``u``; ``cli:<u>`` names CLI user ``u`` (a CLI claim has no owner,
    so that is a separate identity, as it is for ClaimActor)."""
    kind, sep, rest = actor.partition(":")
    if not sep or not rest:
        return None, None
    if kind in ("api", "web"):
        return rest, None
    if kind == "cli":
        return None, rest
    if kind == SessionKind.MCP_HTTP.value:
        parts = actor.split(":", 2)
        if len(parts) == 3 and parts[2]:
            return parts[2], None
    return None, None


def actor_holds_claim(actor: Optional[str], claim: Claim) -> bool:
    """Whether activity recorded as ``actor`` was made by ``claim``'s
    holder: :meth:`ClaimActor.holds` (the same session, or the same
    authenticated user from any session) for the actor strings each front
    end records (#84 §3). The activity log has no claim column to go by
    (see labctl.core.audit), so this and the claim's time window are how
    an action is tied to a claim.

    - MCP: the actor is the claim session itself (``mcp-stdio:...``,
      ``mcp-http:...[:<user>]``); over authenticated HTTP the user also
      matches a claim the same user made elsewhere (``owner``).
    - REST and web UI: ``api:<u>`` / ``web:<u>`` match a claim owned by
      ``u``, and a REST claim of session ``web:<u>`` (that is also how an
      unauthenticated REST caller's ``api:anonymous`` matches its
      ``web:anonymous`` claim, which has no owner).
    - CLI: ``cli:<u>`` matches a CLI claim of session ``cli-<u>@<host>``
      (the actor doesn't carry the host).

    Args:
        actor: The activity row's actor.
        claim: The claim.

    Returns:
        True when the claim's holder made it.
    """
    if not actor:
        return False
    if actor == claim.session_id:
        return True
    user, cli_user = _actor_identity(actor)
    if user is not None:
        if claim.owner and claim.owner == user:
            return True
        if (
            claim.session_kind == SessionKind.WEB.value
            and claim.session_id == f"web:{user}"
            and actor.split(":", 1)[0] in ("api", "web")
        ):
            return True
    if cli_user is not None and claim.session_kind == SessionKind.CLI.value:
        return claim.session_id.startswith(f"cli-{cli_user}@")
    return False


def under_claim(actor: str, at: datetime, claim: Claim, now: datetime) -> bool:
    """Whether an action by ``actor`` logged at ``at`` was made under
    ``claim``: by its holder, between its start and its end.

    Args:
        actor: The activity row's actor.
        at: When it was logged (to the millisecond).
        claim: The claim.
        now: The current time (the end of a claim still held).

    Returns:
        True when the action was the claim holder's, during the claim.
    """
    if claim.acquired_at is None:
        return False
    end = claim_end(claim, now) or now
    # ``at`` is to the millisecond; compare the start at that precision.
    return floor_ms(claim.acquired_at) <= at <= end and actor_holds_claim(actor, claim)


# ---------------------------------------------------------------------------
# The block's parts
# ---------------------------------------------------------------------------


def group_actions(rows: list[tuple[str, Optional[str], str]]) -> list[dict]:
    """``actions_since`` from counted rows of (actor, via, label): one entry
    per (actor, via), sorted by actor then via (None first), count labels
    sorted."""
    groups: dict[tuple[str, Optional[str]], dict[str, int]] = {}
    for actor, via, label in rows:
        counts = groups.setdefault((actor, via), {})
        counts[label] = counts.get(label, 0) + 1
    ordered = sorted(
        groups.items(),
        key=lambda kv: (kv[0][0], kv[0][1] is not None, kv[0][1] or ""),
    )
    return [
        {
            "actor": actor,
            "counts": dict(sorted(counts.items())),
            **({"via": via} if via is not None else {}),
        }
        for (actor, via), counts in ordered
    ]


def holder_entry(
    claim: Claim, end: Optional[datetime], caps: TextCaps, *, observed: bool
) -> dict:
    """One ``holders_since`` entry.

    Args:
        claim: The holder's claim.
        end: When it ended (:func:`claim_end`), None while active.
        caps: How far to shorten its texts.
        observed: Include the observed state recorded at its release (only
            a released claim has one).

    Returns:
        ``{agent_name, custody_id, reason, acquired_at, ended_at, ended,
        statement, note?, observed?}``.
    """
    ended = claim_ended(claim, end)
    entry = {
        "agent_name": truncate(claim.agent_name, caps.agent_name),
        "custody_id": truncate(claim.custody_id, caps.custody_id),
        "reason": truncate(claim.reason, caps.reason),
        "acquired_at": timeutil.iso(claim.acquired_at),
        "ended_at": timeutil.iso(end),
        "ended": ended,
    }
    statement = claim.statement_dict(include_fingerprint=False)
    if statement is not None:
        statement["summary"] = truncate(statement["summary"], caps.summary)
        statement["functional_state"] = truncate(
            statement["functional_state"], caps.functional_state
        )
    entry["statement"] = statement
    if statement is None and ended != "active":
        entry["note"] = CUSTODY_NO_STATEMENT_NOTE.format(reason=ended)
    if observed and claim.has_statement:
        entry["observed"] = claim.release_observed
    return entry


def warning_text(
    claim: Optional[Claim],
    end: Optional[datetime],
    caps: TextCaps,
    *,
    yours: bool = False,
) -> Optional[str]:
    """The warning about a board's most recent ended claim (#84 §3), or
    None: it ended without a statement, or was released as not functional.

    Args:
        claim: The board's most recent ended claim, if any.
        end: When it ended.
        caps: ``agent_name`` (0: leave the name out) and ``warning_state``
            (0: leave the quoted state out).
        yours: The claim was the caller's own (said so instead of naming
            its agent: the short form a block without activity uses).

    Returns:
        The text, or None when nothing is to be said.
    """
    if claim is None:
        return None
    if yours:
        holder = "your last claim"
    elif caps.agent_name == 0:
        holder = "last holder"
    else:
        holder = f"last holder {truncate(claim.agent_name, caps.agent_name)}"
    if not claim.has_statement:
        note = CUSTODY_NO_STATEMENT_NOTE.format(reason=claim_ended(claim, end))
        return f"{holder} {note}"
    if claim.release_functional != "no":
        return None
    text = (
        "you released it as not functional"
        if yours
        else f"{holder} released it as not functional"
    )
    state = claim.release_functional_state
    if state and caps.warning_state != 0:
        text += f": {truncate(state, caps.warning_state)}"
    return text


# Tried in turn for the warning of a block without activity, until the
# block is short enough: the quoted state shorter, then none; for someone
# else's claim (a tie at the baseline), the agent name shorter, then none.
# The last always fits: the longest text without either is 69 characters.
_UNCHANGED_WARNING_CAPS = (
    TextCaps(agent_name=24, warning_state=40),
    TextCaps(agent_name=8, warning_state=16),
    TextCaps(agent_name=0, warning_state=0),
)


def unchanged_block(
    head: dict, last_ended: Optional[Claim], end: Optional[datetime], yours: bool
) -> dict:
    """The compact block without activity: ``head`` (+ ``warning``),
    shorter than CUSTODY_UNCHANGED_MAX_CHARS whatever the texts.

    Args:
        head: activity_since_your_release, baseline, history_complete.
        last_ended: The board's most recent ended claim.
        end: When it ended.
        yours: It was the caller's (with no activity it always is, short
            of a tie at the baseline).

    Returns:
        The block.
    """
    block = head
    for caps in _UNCHANGED_WARNING_CAPS:
        warning = warning_text(last_ended, end, caps, yours=yours)
        if warning is None:
            return head
        block = {**head, "warning": warning}
        if len(json.dumps(block)) < CUSTODY_UNCHANGED_MAX_CHARS:
            break
    return block


@dataclass(frozen=True)
class _Draft:
    """What a compact block with activity shows; each fitting step returns
    a smaller one."""

    holders: tuple[Claim, ...]
    hidden_holders: int
    actions: tuple[dict, ...]
    hidden_actions: int
    fingerprint_collapsed: bool = False
    observed: bool = True
    caps: TextCaps = COMPACT_CAPS


@dataclass(frozen=True)
class _CompactInput:
    """The parts a compact block is drawn from."""

    head: dict
    last_ended: Optional[Claim]
    ends: dict
    fingerprint: Optional[dict]


def _drop_oldest_holder(draft: _Draft) -> _Draft:
    return replace(
        draft, holders=draft.holders[:-1], hidden_holders=draft.hidden_holders + 1
    )


def _drop_last_action(draft: _Draft) -> _Draft:
    return replace(
        draft, actions=draft.actions[:-1], hidden_actions=draft.hidden_actions + 1
    )


def _compact_action(entry: dict, caps: TextCaps) -> dict:
    counts = entry["counts"]
    if caps.counts_kept is not None and len(counts) > caps.counts_kept:
        top = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
        counts = dict(sorted(top[: caps.counts_kept]))
        counts["other"] = sum(n for _, n in top[caps.counts_kept :])
    out = {"actor": truncate(entry["actor"], caps.actor), "counts": counts}
    if "via" in entry:
        out["via"] = truncate(entry["via"], caps.via)
    return out


def _render(source: _CompactInput, draft: _Draft) -> dict:
    """The block ``draft`` describes, keys in #84's order."""
    block = dict(source.head)
    last = source.last_ended
    warning = warning_text(last, source.ends.get(last.id) if last else None, draft.caps)
    if warning:
        block["warning"] = warning
    block["holders_since"] = [
        holder_entry(
            claim,
            source.ends[claim.id],
            draft.caps,
            observed=draft.observed and i == 0,
        )
        for i, claim in enumerate(draft.holders)
    ]
    if draft.hidden_holders:
        block["holders_more"] = f"+{draft.hidden_holders} more: get_custody"
    block["actions_since"] = [_compact_action(a, draft.caps) for a in draft.actions]
    if draft.hidden_actions:
        block["actions_more"] = f"+{draft.hidden_actions} more: get_custody"
    fingerprint = source.fingerprint
    if draft.fingerprint_collapsed and fingerprint:
        block["last_fingerprint"] = f"{len(fingerprint)} keys: get_custody"
    else:
        block["last_fingerprint"] = fingerprint
    return block


def compact_block(
    head: dict,
    last_ended: Optional[Claim],
    ends: dict,
    holders: list[Claim],
    actions: list[dict],
    fingerprint: Optional[dict],
) -> dict:
    """The compact block with activity (#84 §3), at most
    CUSTODY_COMPACT_MAX_BYTES.

    Texts are cut to COMPACT_CAPS and at most 5 holders (newest first) are
    listed. While the block is still too big, in this order:

    1. holders are dropped from the oldest end (one is kept): the newest
       holder matters most, and each one listed is the largest part;
    2. actors are dropped from the end of ``actions_since`` (one is kept):
       a count is less than a holder's statement, and the block still says
       activity happened (``actions_more``);
    3. the fingerprint becomes its key count (``get_custody`` has it): the
       next holder compares it only after deciding to look closer;
    4. the newest holder's observed state is left out;
    5. last resort, every text is cut further in steps down to "…" (and
       each actor keeps its three most frequent labels).

    After step 5 the block is one holder, one actor and fixed-size parts,
    far below the ceiling, so the result always fits (tested with
    worst-case inputs).

    Args:
        head: activity_since_your_release, baseline, history_complete.
        last_ended: The board's most recent ended claim (for ``warning``).
        ends: Each claim's end by id (:func:`claim_end`).
        holders: ``holders_since``, newest first.
        actions: ``actions_since`` (:func:`group_actions`).
        fingerprint: The last release's fingerprint.

    Returns:
        The block.
    """
    source = _CompactInput(head, last_ended, ends, fingerprint)

    def too_big(d: _Draft) -> bool:
        return compact_size(_render(source, d)) > CUSTODY_COMPACT_MAX_BYTES

    listed = tuple(holders[:CUSTODY_COMPACT_MAX_HOLDERS])
    draft = _Draft(listed, len(holders) - len(listed), tuple(actions), 0)
    while too_big(draft) and len(draft.holders) > 1:
        draft = _drop_oldest_holder(draft)
    while too_big(draft) and len(draft.actions) > 1:
        draft = _drop_last_action(draft)
    if too_big(draft):
        draft = replace(draft, fingerprint_collapsed=True)
    if too_big(draft):
        draft = replace(draft, observed=False)
    for factor in _SHRINK_FACTORS:
        if not too_big(draft):
            break
        draft = replace(draft, caps=_shrunk(factor))
    return _render(source, draft)
