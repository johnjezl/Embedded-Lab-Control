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
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

from labctl.core import timeutil
from labctl.core.models import Claim, ClaimActor, ReleaseReason

#: How long activity events are kept: the claim sweep prunes older ones
#: (sweep_claims' default, not configurable). Custody can't see past it.
ACTIVITY_RETENTION_DAYS = 30

#: Activity that counts for custody (#84 §3), keyed on (action,
#: entity_type) because one name can mean two things (``release`` is both
#: a claim release and a binding release). The value is the label the
#: counts in ``actions_since`` use. Rows whose result is ``forbidden`` never
#: count (refused: nothing happened); ``ok``, ``error`` and ``interrupted``
#: do (the hardware may have changed part way). A test checks every action
#: the code records is here or in CUSTODY_IGNORED_ACTIONS, not both.
#:
#: Hardware actions count on the board and on boards sharing its
#: hardware; configuration changes (CUSTODY_CONFIG_ACTIONS) on the board
#: itself only: #84 §3 counts "a change to the board's labctl
#: configuration" and actions "on hardware it shares", and another board's
#: address or name is neither.
_HARDWARE_ACTIONS = {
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
}
_CONFIG_ACTIONS = {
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
}
CUSTODY_ACTIONS: dict[tuple[str, str], str] = {**_HARDWARE_ACTIONS, **_CONFIG_ACTIONS}
CUSTODY_CONFIG_ACTIONS: frozenset[tuple[str, str]] = frozenset(_CONFIG_ACTIONS)

#: Actions the code records that deliberately don't count: the claim
#: lifecycle (claims are reported as holders); ``pre_power_apply`` (a side
#: effect of the power action already counted); ``safe_drive`` (daemon
#: start-up, no board); image files on the host; serial-adapter, SDWire and
#: actuator inventory; creating or deleting a board; adding a relay channel
#: (an unbound channel is on no board: binding it is ``create binding``);
#: deleting an actuator (each binding it removes is recorded as its
#: board's ``delete binding``). Reads and health probes record nothing.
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
        ("create", "actuator_channel"),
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
class Caps:
    """Caps on a custody block's texts, in bytes of their JSON form
    (:func:`truncate`; None: as is). ``warning_agent`` 0 leaves the agent
    name out of the warning; ``counts_kept`` is how many count labels each
    actor keeps (the rest summed as ``other``)."""

    agent_name: Optional[int] = None
    custody_id: Optional[int] = None
    reason: Optional[int] = None
    summary: Optional[int] = None
    functional_state: Optional[int] = None
    warning_agent: Optional[int] = None
    warning_state: Optional[int] = None
    actor: Optional[int] = None
    via: Optional[int] = None
    counts_kept: Optional[int] = None


#: Full mode: everything as recorded; the warning quotes at most 120 bytes
#: of the state (#84 §3), the holder's statement has it whole.
FULL_CAPS = Caps(warning_state=120)

#: Compact. Every text is capped, so a block of one holder (with its
#: compact observed state), one actor and the fingerprint as its key count
#: always fits CUSTODY_COMPACT_MAX_BYTES: each step of compact_block can
#: then stop at that minimum. Worst case, in bytes of each ``"key":value``
#: (every text filling its cap exactly, as ASCII does; timestamps 27
#: characters; counts 10 digits, ``other`` 12). TestCompactWorstCase in
#: tests/unit/test_custody.py builds it: 1469 with one-digit "+N more"
#: and ``relays_more``, made up of:
#:
#: - head: ``activity_since_your_release`` 34, ``baseline`` 40,
#:   ``history_complete`` 24:                                         98
#: - ``warning``: key 12 + "last holder " 12 + agent 24 + " released
#:   it as not functional: " 32 + state 48:                          128
#: - ``holders_since`` with one holder: agent_name 47, custody_id 47,
#:   reason 91 (key + cap), acquired_at 43, ended_at 40, ended 18,
#:   statement 386 (summary 200, functional_state 120, keys),
#:   observed 159, key and punctuation 27:                           858
#: - ``holders_more``, ``actions_more`` ("+8 more: get_custody"):  2 x 37
#: - one actor: actor 32 + via 24 + the 4 longest labels and
#:   ``other``, with their counts, + keys:                           260
#: - ``last_fingerprint`` "32 keys: get_custody":                     41
#: - braces and commas:                                               10
#:
#: Ten-digit "+N more" and ``relays_more`` add 3 x 9: 1496 of 1536.
#: #84 §3 lists summary 200, functional_state 120 and reason 80
#: (characters: here bytes, the same for ASCII text).
COMPACT_CAPS = Caps(
    agent_name=32,
    custody_id=32,
    reason=80,
    summary=200,
    functional_state=120,
    warning_agent=24,
    warning_state=48,
    actor=32,
    via=24,
    counts_kept=4,
)

#: The block without activity (head 107 characters with
#: ``json.dumps``' spaces, plus ``, "warning": ""`` 15): the warning text
#: gets 77. The longest: "last holder released it as not functional: "
#: (43) + the state at 32 = 75, or "your last claim ended without a
#: statement (force-released); state unknown" (73): at most 197 < 200.
#: Someone else's agent name is left out: get_custody names it.
UNCHANGED_CAPS = Caps(warning_agent=0, warning_state=32)

# The compact observed state: power, SD card position, the image flashed
# and the first relays, each text capped (bytes).
_OBSERVED_STATE_BYTES = 8
_OBSERVED_IMAGE_BYTES = 32
_OBSERVED_PURPOSE_BYTES = 16
_OBSERVED_RELAYS = 2
_ELLIPSIS = "…"


def _json_len(text: str) -> int:
    return len(json.dumps(text)) - 2


def truncate(text: Optional[str], cap: Optional[int]) -> Optional[str]:
    """``text`` cut so its JSON form (non-ASCII escaped, quotes not
    counted) is at most ``cap`` bytes, ending in "…" when cut (6 bytes
    escaped; a cap under that gives ""). None: as is."""
    if text is None or cap is None or _json_len(text) <= cap:
        return text
    budget = cap - _json_len(_ELLIPSIS)
    if budget < 0:
        return ""
    kept = []
    for ch in text:
        budget -= _json_len(ch)
        if budget < 0:
            break
        kept.append(ch)
    return "".join(kept) + _ELLIPSIS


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


def actor_holds_claim(actor: Optional[str], claim: Claim) -> bool:
    """Whether activity recorded as ``actor`` was made by ``claim``'s
    holder, by the claim checks' own rule (:meth:`ClaimActor.for_activity`
    and :meth:`ClaimActor.holds`)."""
    return bool(actor) and ClaimActor.for_activity(actor).holds(claim)


def under_claim(actor: str, at: datetime, claim: Claim, until: datetime) -> bool:
    """Whether an action by ``actor`` logged at ``at`` (to the millisecond)
    was made under ``claim``: by its holder, from its start (at that
    precision) to ``until`` (its end, or now while it holds the board)."""
    if claim.acquired_at is None:
        return False
    return floor_ms(claim.acquired_at) <= at <= until and actor_holds_claim(
        actor, claim
    )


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
    claim: Claim, end: Optional[datetime], caps: Caps, *, observed: bool
) -> dict:
    """One ``holders_since`` entry: ``{agent_name, custody_id, reason,
    acquired_at, ended_at, ended, statement, note?, observed?}``, texts cut
    to ``caps``; ``observed`` adds the state recorded at its release (only
    a released claim has one)."""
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


def _observed_text(part: object, key: str, cap: int) -> Optional[str]:
    value = part.get(key) if isinstance(part, dict) else None
    return truncate(value, cap) if isinstance(value, str) else None


def compact_observed(observed: Optional[dict]) -> Optional[dict]:
    """A holder's observed state (ResourceManager.observed_state), compact:
    ``{power, sdwire, image_flashed, relays, relays_more?}`` with the power
    state, the SD card's position, the image's name and up to two relays
    as ``{purpose: state}`` (get_custody full has the rest)."""
    if not isinstance(observed, dict):
        return None
    relays = observed.get("relays")
    relays = relays if isinstance(relays, list) else []
    out = {
        "power": _observed_text(observed.get("power"), "state", _OBSERVED_STATE_BYTES),
        "sdwire": _observed_text(
            observed.get("sdwire"), "position", _OBSERVED_STATE_BYTES
        ),
        "image_flashed": _observed_text(
            observed.get("image_flashed"), "image", _OBSERVED_IMAGE_BYTES
        ),
        "relays": {
            _observed_text(r, "purpose", _OBSERVED_PURPOSE_BYTES)
            or "?": _observed_text(r, "state", _OBSERVED_STATE_BYTES)
            for r in relays[:_OBSERVED_RELAYS]
        },
    }
    if len(relays) > _OBSERVED_RELAYS:
        out["relays_more"] = len(relays) - _OBSERVED_RELAYS
    return out


def warning_text(
    claim: Optional[Claim],
    end: Optional[datetime],
    caps: Caps,
    *,
    yours: bool = False,
) -> Optional[str]:
    """The warning about a board's most recent ended claim (#84 §3), or
    None: it ended without a statement, or was released as not functional.
    ``yours``: it was the caller's own (said so instead of naming its
    agent); ``caps.warning_agent`` 0 leaves the agent name out."""
    if claim is None:
        return None
    if yours:
        holder = "your last claim"
    elif caps.warning_agent == 0:
        holder = "last holder"
    else:
        holder = f"last holder {truncate(claim.agent_name, caps.warning_agent)}"
    if not claim.has_statement:
        note = CUSTODY_NO_STATEMENT_NOTE.format(reason=claim_ended(claim, end))
        return f"{holder} {note}"
    if claim.release_functional != "no":
        return None
    text = "you" if yours else holder
    text += " released it as not functional"
    state = claim.release_functional_state
    if state:
        text += f": {truncate(state, caps.warning_state)}"
    return text


def unchanged_block(
    head: dict, last_ended: Optional[Claim], end: Optional[datetime], yours: bool
) -> dict:
    """The compact block without activity: ``head`` (+ ``warning``, cut to
    UNCHANGED_CAPS), shorter than CUSTODY_UNCHANGED_MAX_CHARS whatever the
    texts. ``yours``: the last ended claim was the caller's (with no
    activity it always is, short of a tie at the baseline)."""
    warning = warning_text(last_ended, end, UNCHANGED_CAPS, yours=yours)
    return {**head, "warning": warning} if warning else head


def _compact_action(entry: dict) -> dict:
    counts = entry["counts"]
    kept = COMPACT_CAPS.counts_kept
    if len(counts) > kept:
        top = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
        counts = dict(sorted(top[:kept]))
        counts["other"] = sum(n for _, n in top[kept:])
    out = {"actor": truncate(entry["actor"], COMPACT_CAPS.actor), "counts": counts}
    if "via" in entry:
        out["via"] = truncate(entry["via"], COMPACT_CAPS.via)
    return out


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

    Texts are cut to COMPACT_CAPS, at most 5 holders (newest first) are
    listed, the newest with its compact observed state. While the block is
    still too big:

    1. holders are dropped from the oldest end (one is kept): the newest
       holder matters most, and each one is the largest part;
    2. actors are dropped from the end of ``actions_since`` (one is kept):
       a count is less than a holder's statement, and ``actions_more``
       still says there was more;
    3. the fingerprint becomes its key count (``get_custody`` has it).

    What is left then fits (see COMPACT_CAPS).

    Args:
        head: activity_since_your_release, baseline, history_complete.
        last_ended: The board's most recent ended claim (for ``warning``).
        ends: Each claim's end by id (:func:`claim_end`).
        holders: ``holders_since``, newest first.
        actions: ``actions_since`` (:func:`group_actions`).
        fingerprint: The last release's fingerprint.
    """
    last_end = ends.get(last_ended.id) if last_ended else None
    warning = warning_text(last_ended, last_end, COMPACT_CAPS)
    entries = [
        holder_entry(c, ends[c.id], COMPACT_CAPS, observed=False)
        for c in holders[:CUSTODY_COMPACT_MAX_HOLDERS]
    ]
    if entries and holders[0].has_statement:
        entries[0]["observed"] = compact_observed(holders[0].release_observed)
    shown_actions = [_compact_action(a) for a in actions]
    shown_fingerprint: object = fingerprint

    def render() -> dict:
        block = dict(head)
        if warning:
            block["warning"] = warning
        block["holders_since"] = entries
        if len(holders) > len(entries):
            block["holders_more"] = f"+{len(holders) - len(entries)} more: get_custody"
        block["actions_since"] = shown_actions
        if len(actions) > len(shown_actions):
            hidden = len(actions) - len(shown_actions)
            block["actions_more"] = f"+{hidden} more: get_custody"
        block["last_fingerprint"] = shown_fingerprint
        return block

    def too_big() -> bool:
        return compact_size(render()) > CUSTODY_COMPACT_MAX_BYTES

    while too_big() and len(entries) > 1:
        entries.pop()
    while too_big() and len(shown_actions) > 1:
        shown_actions.pop()
    if too_big() and fingerprint:
        shown_fingerprint = f"{len(fingerprint)} keys: get_custody"
    return render()
