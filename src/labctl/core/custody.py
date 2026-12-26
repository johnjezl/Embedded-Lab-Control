"""
Device custody (#84, #85, #86): what labctl recorded about a board since a
holder's last claim on it.

This module is the pure part. It says which activity counts, how an
action is tied to a claim, and how the custody block is laid out and kept
small. :meth:`labctl.core.manager.ResourceManager.get_custody` reads the
claims and the activity log, then builds the block with these functions.

Custody reports *recorded* activity only. labctl doesn't see changes made
over SSH to a board's own OS, direct ser2net connections, or work at the
bench.
"""

from __future__ import annotations

import json
from bisect import bisect_right
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from itertools import accumulate
from typing import Iterable, Mapping, NamedTuple, Optional, Sequence, Union

from labctl.core import timeutil
from labctl.core.audit import ACTIVITY_RETENTION_DAYS
from labctl.core.models import (
    Claim,
    ClaimActor,
    CustodyChange,
    ReleaseReason,
    json_object,
)

# Activity that counts for custody (#84 §3).
#
# - The key is (action, entity_type), because one action name can mean two
#   things: ``release`` is both a claim release and a binding release.
# - The value is the label used in the counts of ``actions_since``.
# - A row whose result is ``forbidden`` never counts: it was refused, so
#   nothing happened. ``ok``, ``error`` and ``interrupted`` rows count: the
#   hardware may have changed part way.
# - Hardware actions count on the board. On a board sharing some of its
#   hardware, they count only when they use that shared hardware
#   (HARDWARE_USED): a flash of the other board's own SD card doesn't
#   touch this board, even when the two share a plug outlet.
# - Configuration changes count on the board itself only. #84 §3 counts "a
#   change to the board's labctl configuration" and actions "on hardware it
#   shares". Another board's address or name is neither.
#
# A test checks that every action the code records is in CUSTODY_ACTIONS or
# in CUSTODY_IGNORED_ACTIONS, and never in both.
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
    # A pre_power strap a power action drove: counts on the other boards
    # bound to the channel, not on its own board (counted_rows), whose
    # power action counts.
    ("pre_power_apply", "binding"): "pre_power_apply",
    # A relay verb recorded on another board bound to the channel (#57).
    ("actuate", "sbc"): "actuate",
    ("press", "sbc"): "press",
    ("release_binding", "sbc"): "release_binding",
    ("actuator_set", "sbc"): "actuator_set",
    ("pre_power_apply", "sbc"): "pre_power_apply",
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

_PLUG = frozenset({"plug"})
_SDWIRE = frozenset({"sdwire"})
_SERIAL = frozenset({"serial"})
_RELAY = frozenset({"relay"})

#: The hardware each hardware action's label uses, as the kinds of
#: :meth:`ResourceManager.hardware_sharers`. An action recorded on a board
#: sharing hardware with this one counts only if it uses a kind they share.
#:
#: - Power and the recovery composites switch the plug outlet. (A
#:   composite's relay press is recorded as its own binding row.)
#: - boot_test power-cycles and may first deploy an image through the
#:   SDWire. Its row says which it did (``touched``: :func:`hardware_used`);
#:   this is for rows from before that was recorded. It only reads the
#:   console, which changes nothing on a board sharing the serial device.
#: - A binding verb, a raw channel write or a pre_power strap drives a
#:   relay channel.
#:
#: A test checks that every hardware label has an entry.
HARDWARE_USED: dict[str, frozenset[str]] = {
    "power_on": _PLUG,
    "power_off": _PLUG,
    "power_cycle": _PLUG,
    "enter_recovery": _PLUG,
    "exit_recovery": _PLUG,
    "sdwire_to_host": _SDWIRE,
    "sdwire_to_dut": _SDWIRE,
    "sdwire_update": _SDWIRE,
    "flash_image": _SDWIRE,
    "serial_send": _SERIAL,
    "boot_test": _PLUG | _SDWIRE,
    "actuate": _RELAY,
    "press": _RELAY,
    "release_binding": _RELAY,
    "actuator_set": _RELAY,
    "pre_power_apply": _RELAY,
}

#: Actions the code records that deliberately don't count:
#:
#: - the claim lifecycle: claims are reported as holders instead (and a
#:   holder's declared changes, ``record_change``, under it);
#: - ``safe_drive``: daemon start-up, on no board;
#: - image uploads and deletions: files on the host, not a board;
#: - serial-adapter, SDWire and actuator inventory;
#: - creating or deleting a board;
#: - adding a relay channel: an unbound channel is on no board, and binding
#:   it is recorded as ``create binding``;
#: - deleting an actuator: each binding it removes is recorded as that
#:   board's ``delete binding``;
#: - power watches: they change how often labctl samples the outlet;
#: - console captures to a file: they send the board nothing.
#:
#: Reads and health probes record nothing.
CUSTODY_IGNORED_ACTIONS: frozenset[tuple[str, str]] = frozenset(
    {
        ("claim", "sbc"),
        ("release", "sbc"),
        ("force_release", "sbc"),
        ("claim_expired", "sbc"),
        ("claim_renew", "sbc"),
        ("claim_refused", "sbc"),
        ("claim_override", "sbc"),
        # Always under the holder's own claim, and reported as that
        # holder's declared changes (#86).
        ("record_change", "sbc"),
        ("release_request", "sbc"),
        ("session_lost", "sbc"),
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
        # A power watch changes how often labctl samples the outlet, not
        # the board (#94).
        ("power_watch", "sbc"),
        ("power_unwatch", "sbc"),
        # A capture to a file only reads the console (#133).
        ("serial_capture_start", "sbc"),
        ("serial_capture_end", "sbc"),
    }
)

#: The most a compact block with activity may take (#84 §3: ~1.5 KB). It
#: is measured in bytes of ``json.dumps(block, separators=(",", ":"))``.
#: That form escapes non-ASCII (up to 12 bytes a character), so it bounds
#: any encoding of the block.
CUSTODY_COMPACT_MAX_BYTES = 1536
#: The most holders a compact block lists. The rest are "+N more".
CUSTODY_COMPACT_MAX_HOLDERS = 5
#: A compact block without activity, warning included, is shorter than
#: this, measured as ``len(json.dumps(block))`` (#84 §3: "under ~200
#: characters").
CUSTODY_UNCHANGED_MAX_CHARS = 200
#: How a claim that ended without a statement reads (#84 §2).
CUSTODY_NO_STATEMENT_NOTE = "ended without a statement ({reason}); state unknown"
#: What every full custody display says (``labctl custody``, the web
#: dashboard's custody timeline): "no activity" is "none on record".
CUSTODY_RECORDED_ONLY = (
    "Custody shows only activity recorded through labctl, not changes over "
    "SSH to the board's OS, direct ser2net connections, or at the bench. "
    "Compare the last fingerprint with the board before relying on memory."
)


@dataclass(frozen=True)
class Caps:
    """The caps on a custody block's texts.

    Each cap is in bytes of the text's JSON form (see :func:`truncate`).
    None leaves the text as it is. ``warning_agent`` 0 leaves the agent
    name out of the warning. ``counts_kept`` is how many count labels each
    actor keeps; the rest are summed as ``other``. ``change_description``
    and ``change_revert_hint`` cap a declared change's texts (#86).
    """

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
    change_description: Optional[int] = None
    change_revert_hint: Optional[int] = None


#: Full mode shows everything as recorded. Only the warning's quote of the
#: state is cut, to 120 bytes (labctl's choice, so the warning stays a
#: line); the holder's statement has it all.
FULL_CAPS = Caps(warning_state=120)

#: Compact mode. Every text is capped. These caps are labctl's choices,
#: picked so that the block stays within #84's size (~1.5 KB): a block of
#: one holder (with its compact observed state), one actor and the
#: fingerprint's key count always fits CUSTODY_COMPACT_MAX_BYTES. Each
#: step of compact_block can stop there.
#:
#: The worst case, in bytes. Every text fills its cap exactly, as ASCII
#: does. Timestamps are 27 characters. Counts have 10 digits, ``other``
#: 12, and "+N more" 10. TestCompactWorstCase in tests/unit/test_custody.py
#: measures each part again and fails if they no longer add up.
#:
#: - head: ``activity_since_your_release``, ``baseline``,
#:   ``history_complete``:                                            98
#: - ``warning``: "last holder " + agent 24 + " released it as not
#:   functional: " + state 40, with its key:                         120
#: - ``holders_since`` with one holder, observed state included:     891
#: - that holder's declared changes (#86) as their count,
#:   ``,"changes":100`` (CHANGES_MAX_PER_CLAIM):                       14
#:   (a count is never cut: rows written past record_change's cap take
#:   a byte a digit, and up to 999999 still fit the 8 bytes left)
#: - ``holders_more`` and ``actions_more``:                       2 x 46
#: - one actor: actor 34, via_relay 24, 4 labels and ``other``:      268
#: - ``last_fingerprint``, as "32 keys: get_custody":                 41
#: - braces and commas:                                               10
#:
#: Total 1534 of 1536. The caps are in bytes, not characters: the same
#: for ASCII text, and what bounds the block's size.
#:
#: Declared changes' texts (description 80, revert hint 48) are not in
#: the worst case: compact_block turns a holder's change texts into their
#: count before it drops any holder, and gives a holder its texts back
#: only where they fit.
COMPACT_CAPS = Caps(
    agent_name=28,
    custody_id=34,
    reason=80,
    summary=200,
    functional_state=120,
    warning_agent=24,
    warning_state=40,
    actor=34,
    via=24,
    counts_kept=4,
    change_description=80,
    change_revert_hint=48,
)

#: The block without activity. Its head takes 107 characters (with the
#: spaces ``json.dumps`` adds), and ``, "warning": ""`` 15 more. That
#: leaves 77 for the warning text. The longest warnings:
#:
#: - "last holder released it as not functional: " (43) + state 32 = 75;
#: - "your last claim ended without a statement (force-released); state
#:   unknown" (73).
#:
#: So the block is at most 197 characters. Someone else's agent name is
#: left out; get_custody names it.
UNCHANGED_CAPS = Caps(warning_agent=0, warning_state=32)

# A custody id or actor is cut in the middle: its start and its last 16
# bytes are kept. The tail is what tells ids apart: the MCP connection
# (``...#<mcp-session-id>``) or the user (``mcp-http:<pid>-<epoch>:<user>``).
_ID_TAIL_BYTES = 16
# The compact observed state: the power state, the SD card's position, the
# image flashed and the first two relays, each text capped (bytes). A relay
# purpose keeps its last 8 bytes: purposes often share a long prefix.
_OBSERVED_STATE_BYTES = 8
_OBSERVED_IMAGE_BYTES = 24
_OBSERVED_PURPOSE_BYTES = 16
_OBSERVED_PURPOSE_TAIL_BYTES = 8
_OBSERVED_RELAYS = 2
_ELLIPSIS = "…"


def _json_len(text: str) -> int:
    return len(json.dumps(text)) - 2


def _fit(chars: Iterable[str], budget: int) -> list[str]:
    """The leading characters of ``chars`` whose JSON form fits ``budget``."""
    kept = []
    for ch in chars:
        budget -= _json_len(ch)
        if budget < 0:
            break
        kept.append(ch)
    return kept


def truncate(text: Optional[str], cap: Optional[int], tail: int = 0) -> Optional[str]:
    """``text`` cut so that its JSON form is at most ``cap`` bytes.

    The JSON form escapes non-ASCII; the quotes don't count. A cut text has
    "…" in it, which takes 6 bytes escaped. With ``tail``, the cut is in the
    middle: the last ``tail`` bytes are kept after the "…". A cap too small
    for the "…" gives "". None (text or cap) leaves the text as it is.
    """
    if text is None or cap is None or _json_len(text) <= cap:
        return text
    budget = cap - _json_len(_ELLIPSIS)
    if budget < 0:
        return ""
    end = _fit(reversed(text), min(tail, budget))[::-1]
    budget -= sum(_json_len(ch) for ch in end)
    return "".join(_fit(text, budget)) + _ELLIPSIS + "".join(end)


def short_custody_id(text: Optional[str]) -> Optional[str]:
    """A custody id (or actor) shortened as a compact block shows it: cut
    in the middle to COMPACT_CAPS.custody_id, its tail kept."""
    return truncate(text, COMPACT_CAPS.custody_id, _ID_TAIL_BYTES)


#: The most bytes (JSON form) of an agent name the web timeline shows in
#: a heading; the full name is its title (#87).
WEB_AGENT_NAME_CAP = 64


def short_agent_name(text: Optional[str]) -> Optional[str]:
    """An agent name shortened for a heading: cut in the middle to
    WEB_AGENT_NAME_CAP, its tail kept."""
    return truncate(text, WEB_AGENT_NAME_CAP, _ID_TAIL_BYTES)


def preview_text(text: Optional[str], limit: int) -> Optional[str]:
    """The start of a long free text, for a preview: at most ``limit``
    characters with the "…". Cut at the last space in the final fifth when
    there is one (not mid-word), else at the limit (a long word, or text
    with no spaces)."""
    if text is None or len(text) <= limit:
        return text
    cut = text[: limit - 1]
    space = max(cut.rfind(" "), cut.rfind("\n"))
    if space >= limit * 4 // 5:
        cut = cut[:space]
    return cut.rstrip() + "\u2026"


def floor_ms(dt: datetime) -> datetime:
    """``dt`` cut to the millisecond, the precision activity is logged at."""
    return dt.replace(microsecond=dt.microsecond // 1000 * 1000)


def compact_size(block: dict) -> int:
    """A block's size, as CUSTODY_COMPACT_MAX_BYTES measures it."""
    return len(json.dumps(block, separators=(",", ":")).encode("utf-8"))


# ---------------------------------------------------------------------------
# Claims: when they ended, who acted under them
# ---------------------------------------------------------------------------


def claim_end(claim: Claim, now: datetime) -> Optional[datetime]:
    """When ``claim`` stopped holding its board; None while it holds it.

    A claim that ran out ended at its deadline. That is earlier than its
    ``released_at``, which is when a sweep got to it, maybe much later.
    (claim_sbc also sweeps the caller's own expired claim when it claims
    again.) Activity after the deadline was not under the claim. A claim
    past its deadline that no sweep has reached has ended too.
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
        # An unknown stored reason reads as an end without a statement.
        return (claim.release_reason or ReleaseReason.EXPIRED).value
    return "active" if end is None else ReleaseReason.EXPIRED.value


def custody_identity(
    held: Optional[Claim],
    own: bool,
    custody_id: Optional[str],
    fallback: str,
) -> tuple[str, Optional[str]]:
    """The caller's custody identity on a board, and the note to show
    with it: the one rule every surface follows (#84 §1, §5).

    ``held`` is the board's open claim, if any; ``own`` whether it is the
    caller's own (each surface decides: the same claim session, and over
    MCP HTTP the same connection); ``custody_id`` the one the caller gave
    (None: none); ``fallback`` the caller's identity without one (over MCP
    the one it last used on the board, else its default).

    1. The caller's own claim: its custody_id, whatever ``custody_id``
       says, so your own claim is never another holder to you.
    2. Else ``custody_id``.
    3. Else ``fallback``.

    The note is None unless ``custody_id`` differs from the held claim's,
    which keeps its own: it says so, and for another session's claim of
    the same user (D015) that the report is for ``custody_id``.
    """
    if held is not None and own and held.custody_id:
        identity = held.custody_id
    else:
        identity = custody_id or fallback
    note = None
    if held is not None and custody_id is not None and custody_id != held.custody_id:
        if identity == held.custody_id:
            note = (
                f"custody_id {custody_id!r} was not applied: your claim keeps "
                f"its custody_id {held.custody_id!r}. Release it and claim "
                "again to change it."
            )
        else:
            note = (
                f"custody_id {custody_id!r} was not applied: the held claim "
                f"(another session of yours) keeps custody_id "
                f"{held.custody_id!r}; this report is for {custody_id!r}."
            )
    return identity, note


def parse_since(since: Union[str, datetime, None]) -> Optional[datetime]:
    """``since`` as aware UTC (None: none given). ValueError if it isn't a
    timestamp, or its UTC time is out of range."""
    if since is None:
        return None
    if isinstance(since, (datetime, str)):
        parsed = timeutil.from_db(since)
        if parsed is not None:
            return parsed
    raise ValueError(f"since: not a timestamp (or out of range): {since!r}")


@dataclass
class Selection:
    """The claims a custody block reports on (see :func:`select_claims`).

    ``custody``: the caller's custody identity; None: no identity (no
    claim is its own). ``ends``: each claim's end by id
    (:func:`claim_end`). ``own``: the caller's claims. ``holders``: the
    holders since the baseline, newest first. ``start``: where counted
    activity starts (the baseline, or the horizon without one).
    ``to_the_second``: ends stored to the second, as (claim id, column).
    """

    custody: Optional[str]
    now: datetime
    claims: list[Claim]
    ends: dict[int, Optional[datetime]]
    own: list[Claim]
    holders: list[Claim]
    baseline: Optional[datetime]
    start: datetime
    history_complete: bool
    to_the_second: frozenset[tuple[int, str]]
    #: How many holders there are, when ``holders`` has only the newest
    #: (the compact block's); None: ``holders`` has them all.
    holders_total: Optional[int] = None

    @property
    def holder_count(self) -> int:
        """How many holders there are since the baseline."""
        if self.holders_total is not None:
            return self.holders_total
        return len(self.holders)

    def until(self, claim: Claim) -> datetime:
        """Up to when the holder's actions were under ``claim``: its end,
        or now while it holds the board. An end stored to the second
        (before v16) was somewhere in that second, so the whole second
        counts."""
        end = self.ends[claim.id]
        if end is None:
            return self.now
        column = "released_at" if end == claim.released_at else "expires_at"
        if (claim.id, column) in self.to_the_second:
            return end + timedelta(seconds=1) - timedelta(microseconds=1)
        return end


def custody_horizon(now: datetime, retention_days: int) -> datetime:
    """How far back custody reports without a baseline: the activity log's
    retention, or the claims' if shorter."""
    return now - timedelta(days=min(retention_days, ACTIVITY_RETENTION_DAYS))


def select_claims(
    claims: list[Claim],
    to_the_second: Iterable[tuple[int, str]],
    custody: Optional[str],
    *,
    since: Optional[datetime],
    now: datetime,
    retention_days: int,
) -> Selection:
    """Pick the baseline and the holders (the definitions are in
    :meth:`ResourceManager.get_custody`). ``claims`` are the board's, oldest
    first: every one that can matter (:meth:`ResourceManager._board_claims`
    leaves out claims that ended before the start, other than the last
    one ended and the last one released). ``custody`` None is no
    identity: no claim is its own, so there is no baseline claim and every
    claim is another holder's."""
    horizon = custody_horizon(now, retention_days)
    ends = {c.id: claim_end(c, now) for c in claims}
    if custody is None:
        own: list[Claim] = []
        others = list(claims)
    else:
        own = [c for c in claims if c.custody_id == custody]
        others = [c for c in claims if c.custody_id != custody]
    ended_own = [c for c in own if ends[c.id] is not None]
    baseline_claim = max(ended_own, key=lambda c: c.id, default=None)
    if since is not None:
        baseline: Optional[datetime] = since
        holders = [c for c in others if ends[c.id] is None or ends[c.id] > since]
    elif baseline_claim is not None:
        baseline = ends[baseline_claim.id]
        holders = [c for c in others if c.id > baseline_claim.id]
    else:
        baseline = None
        holders = [c for c in others if ends[c.id] is None or ends[c.id] > horizon]
    holders.sort(key=lambda c: c.id, reverse=True)
    return Selection(
        custody=custody,
        now=now,
        claims=claims,
        ends=ends,
        own=own,
        holders=holders,
        baseline=baseline,
        start=baseline if baseline is not None else horizon,
        history_complete=baseline is not None and baseline >= horizon,
        to_the_second=frozenset(to_the_second),
    )


class Row(NamedTuple):
    """A counted activity row: who, when (to the millisecond), its label,
    and what it went through when that isn't the reported board: ``via``
    names it, and ``via_key`` (one of VIA_KEYS) says what it is.

    ``at`` is None when the stored time can't be read (not a timestamp, or
    out of range once in UTC). Such a row counts as activity at an unknown
    time (#101): something was done to the board, and custody warns rather
    than hides. It can't be tied to a claim (:func:`unattributed`), and
    :func:`actions_by_period` lists it apart."""

    actor: str
    at: Optional[datetime]
    label: str
    via: Optional[str]
    via_key: str = "via"


#: What an action on shared hardware went through, as the keys an
#: ``actions_since`` entry has at most one of (#99): another board
#: (``via``), a relay channel written directly (``via_relay``:
#: ``<actuator>[<channel>]``), or a serial port on no board (``via_port``:
#: its alias, or its device path).
VIA_KEYS = ("via", "via_relay", "via_port")


def via_text(entry: Mapping) -> str:
    """What an ``actions_since`` entry went through, for people ("" when
    it was on the board itself)."""
    if entry.get("via"):
        return f"on '{entry['via']}', which shares hardware"
    if entry.get("via_relay"):
        return f"via relay {entry['via_relay']}"
    if entry.get("via_port"):
        return f"via port {entry['via_port']}"
    return ""


def unattributed(
    rows: list[Row], claims: Iterable[Claim], selection: Selection
) -> list[Row]:
    """``rows`` not made under any of ``claims``: by the claim's holder
    (the claim checks' own rule: :meth:`ClaimActor.for_activity`, then
    :meth:`ClaimActor.holds`, through the same keys), from its start (to
    the millisecond, as rows are logged) up to ``selection.until(claim)``.
    A row at an unknown time (``at`` None) is never under a claim.

    Claim windows are indexed by holder identity
    (:meth:`ClaimActor.claim_keys`) and bisected, so the cost grows with
    rows plus claims, not their product.
    """
    lowest = floor_ms(selection.start)
    by_key: dict[tuple[str, str], list[tuple[datetime, datetime]]] = {}
    for claim in claims:
        if claim.acquired_at is None:
            continue
        until = selection.until(claim)
        if until < lowest:
            continue
        window = (floor_ms(claim.acquired_at), until)
        for key in ClaimActor.claim_keys(claim):
            by_key.setdefault(key, []).append(window)
    # Per identity: window starts, windows, and the latest end so far (for
    # the walk back; claims on a board are exclusive, so it is short).
    index = {}
    for key, windows in by_key.items():
        windows.sort()
        reach = list(accumulate((w[1] for w in windows), max))
        index[key] = ([w[0] for w in windows], windows, reach)
    keys_of: dict[str, frozenset[tuple[str, str]]] = {}

    def held(actor: str, at: datetime) -> bool:
        keys = keys_of.get(actor)
        if keys is None:
            keys = keys_of[actor] = (
                ClaimActor.for_activity(actor).keys() if actor else frozenset()
            )
        for key in keys:
            if key not in index:
                continue
            starts, windows, reach = index[key]
            i = bisect_right(starts, at) - 1
            while i >= 0 and reach[i] >= at:
                if windows[i][1] >= at:
                    return True
                i -= 1
        return False

    return [row for row in rows if row.at is None or not held(row.actor, row.at)]


# ---------------------------------------------------------------------------
# Placing activity rows on the board
# ---------------------------------------------------------------------------


class BoardMap(NamedTuple):
    """Where activity rows land for custody: ``board``, and the boards
    sharing its hardware (``names``, every one of them).

    - ``shares``: per kind of hardware (plug, sdwire, serial, relay), the
      boards sharing that kind (:meth:`ResourceManager.hardware_sharers`).
    - ``ids``, ``ports``: board names by SBC id and by serial port id.
    - ``channels``: by relay channel id, the boards bound to it, for the
      channels on this board's relays (several boards when actuator records
      name one relay).
    - ``unshared_bindings``: ids of sharing boards' bindings on relay
      channels this board isn't on.
    - ``bindings``: the board each binding (by id) is on, every board's; a
      deleted binding's too, when its ``delete`` row says which board it
      was on: a binding row is placed by its id.
    - ``boards``: every board's name, to place the row of another deleted
      binding by its name.
    """

    board: str
    names: frozenset[str]
    shares: Mapping[str, frozenset[str]]
    ids: Mapping[int, str]
    ports: Mapping[int, str]
    channels: Mapping[int, frozenset[str]]
    unshared_bindings: frozenset[int]
    bindings: Mapping[int, str] = {}
    boards: frozenset[str] = frozenset()


def row_sbc_id(row: Mapping) -> Optional[int]:
    """The id of the board a row about its plug, port, address, SDWire or
    binding records in its details (``sbc_id``); None for a row from before
    that was recorded (#96)."""
    sbc_id = (json_object(row["details"]) or {}).get("sbc_id")
    return sbc_id if type(sbc_id) is int else None


def row_boards(row: Mapping, board_map: BoardMap) -> set[str]:
    """The boards (of ``board_map.names``) an activity row is about: by the
    board's id where the row has it, so a rename since doesn't matter
    (#96)."""
    kind = row["entity_type"]
    entity_id = row["entity_id"]
    entity_name = row["entity_name"]
    names = board_map.names
    if kind == "sbc":
        if entity_id is not None:
            name = board_map.ids.get(entity_id)
            return {name} if name else set()
        return {entity_name} if entity_name in names else set()
    if kind in ("serial_port", "power_plug", "network_address", "sdwire"):
        sbc_id = row_sbc_id(row)
        if sbc_id is not None:
            return {board_map.ids[sbc_id]} if sbc_id in board_map.ids else set()
    if kind == "serial_port":
        # A write to the port names the port, whose alias may be a board's
        # name (#99); a configuration change names the board. A write from
        # before rows said which (``port``) counts by name: it may be the
        # only row, as such a board got no echo then.
        is_port = "port" in (json_object(row["details"]) or {})
        by_name = not is_port and entity_name in names
        found = {entity_name} if by_name else set()
        if entity_id in board_map.ports:
            found.add(board_map.ports[entity_id])
        return found
    if kind in ("power_plug", "network_address", "sdwire"):
        return {entity_name} if entity_name in names else set()
    if kind == "binding":
        if entity_id in board_map.unshared_bindings:
            return set()
        if entity_id in board_map.bindings:  # its board is known
            name = board_map.bindings[entity_id]
            return {name} if name in names else set()
        # Another deleted binding, by its name "<board>:<purpose>": the longest
        # board name it starts with (a board name may itself contain ":").
        matches = [
            n
            for n in board_map.boards | names
            if (entity_name or "").startswith(f"{n}:")
        ]
        if not matches:
            return set()
        name = max(matches, key=len)
        return {name} if name in names else set()
    if kind == "actuator_channel":
        return set(board_map.channels.get(entity_id, ()))
    return set()


def hardware_used(label: str, details: Mapping) -> frozenset[str]:
    """The kinds of shared hardware an action used: what its row says it
    touched (``touched``, recorded by a boot test, #97), else everything
    an action of its label may use (HARDWARE_USED), as for a value that
    can't be made out."""
    uses = HARDWARE_USED.get(label, frozenset())
    touched = details.get("touched")
    if isinstance(touched, list) and all(k in list(uses) for k in touched):
        return frozenset(touched)
    return uses


def counted_rows(rows: Iterable[Mapping], board_map: BoardMap) -> list[Row]:
    """The activity rows that count for ``board_map.board`` (#84 §3).

    ``rows`` are CUSTODY_ACTIONS rows, not refused.

    - A row on the board counts.
    - A configuration change counts on the board itself only
      (CUSTODY_CONFIG_ACTIONS).
    - Echoes: an action on shared hardware (plug outlet, SDWire, serial
      device, relay channel) is also recorded, once the hardware was
      touched, on each board sharing it then, with ``details.via`` naming
      the board it was done on (:func:`labctl.core.audit.record_on_sharers`;
      a raw channel write: the channel, with ``details.channel_id``). An
      echo counts on its own board only (a board that was affected has
      its own). It is dropped while the original row counts here: the
      origin board (``details.via_id``, so a rename doesn't matter; by
      ``via`` name for an echo without one) is this board or still shares
      the hardware the action uses (the channel is
      still on this board's relays), so one action counts once. An echo
      without ``via_id`` of a channel write or of a write to a serial port
      on no board went through no board: ``via_key`` says so (#99). Once the
      hardware stops being shared (unassigned, port removed, unbound) the
      original row no longer counts here and the echo does.
    - Fallback, for rows from before echoes were recorded: a hardware
      action on a sharing board counts if it uses hardware the two share
      now (:func:`hardware_used`), with ``via`` naming that board. The placement
      is by the current configuration, so it can count a row from before
      the boards shared that hardware (another board's power cycle before
      it moved onto this board's outlet). That is a false positive, in
      the safe direction: the warning says the board may have changed.
      Likewise the row of a deleted binding whose board isn't on record
      is placed by its name, the longest current board name it starts
      with: if the board it was on is gone too, a board whose name prefixes
      it ("a" for "a:b:reset") can count it. (Its echo, if any, is dropped
      while that board shares the hardware, so it isn't counted twice.)
    """
    board = board_map.board

    def shared(name: str, uses: frozenset[str]) -> bool:
        return any(name in board_map.shares[k] for k in uses)

    counted = []
    for row in rows:
        pair = (row["action"], row["entity_type"])
        label = CUSTODY_ACTIONS[pair]
        details = json_object(row["details"]) or {}
        uses = hardware_used(label, details)
        boards = row_boards(row, board_map)
        if board not in boards:
            if pair in CUSTODY_CONFIG_ACTIONS:
                continue
            boards = {b for b in boards if shared(b, uses)}
            if not boards:
                continue
        via = details.get("via")
        via = via if isinstance(via, str) else None
        channel_id = details.get("channel_id")
        channel_id = channel_id if isinstance(channel_id, int) else None
        # The origin board by id (it may have been renamed since), by name
        # for an echo without one, unless that names a channel or a port.
        via_id = details.get("via_id")
        via_key = "via"
        if isinstance(via_id, int):
            origin = board_map.ids.get(via_id)
        elif via is not None and channel_id is not None:
            via_key, origin = "via_relay", None
        elif via is not None and label == "serial_send":
            via_key, origin = "via_port", None
        else:
            origin = via
        if label == "pre_power_apply" and board in boards and via is None:
            continue  # the board's own strap: its power action counts
        if via is not None and (
            board not in boards  # another board's echo: this one has its own
            or origin == board
            or (origin is not None and shared(origin, uses))
            or channel_id in board_map.channels
        ):
            continue
        counted.append(
            Row(
                actor=row["actor"] or "internal",
                at=timeutil.from_db(row["logged_at"]),
                label=label,
                via=via if board in boards else min(boards),
                via_key=via_key if board in boards else "via",
            )
        )
    return counted


# ---------------------------------------------------------------------------
# The block's parts
# ---------------------------------------------------------------------------


def group_actions(rows: Iterable[Row]) -> list[dict]:
    """``actions_since`` from counted rows.

    There is one entry per actor and what it went through (``via``,
    ``via_relay`` or ``via_port``: VIA_KEYS; none of them for the board
    itself). Entries are sorted by actor, then by that (none first). Count
    labels are sorted.
    """
    groups: dict[tuple[str, Optional[str], str], dict[str, int]] = {}
    for row in rows:
        counts = groups.setdefault((row.actor, row.via, row.via_key), {})
        counts[row.label] = counts.get(row.label, 0) + 1
    ordered = sorted(
        groups.items(),
        key=lambda kv: (kv[0][0], kv[0][1] is not None, kv[0][1] or "", kv[0][2]),
    )
    return [
        {
            "actor": actor,
            "counts": dict(sorted(counts.items())),
            **({via_key: via} if via is not None else {}),
        }
        for (actor, via, via_key), counts in ordered
    ]


def actions_by_period(
    rows: list[Row], selection: Selection, *, before_listed: bool = False
) -> Union[list[dict], tuple[list[dict], list[dict]]]:
    """``actions_by_period`` (full mode): ``rows`` (the counted rows of
    ``actions_since``) placed in time, between and during the holders.

    The periods, oldest to newest: from the start to the oldest holder's
    ``acquired_at``; each holder's window (``acquired_at`` to
    ``ended_at``, ``during``: true); the gap from its end to the next
    holder's ``acquired_at``; after the newest holder (when it has ended),
    the gap up to now. A gap's ``from`` and ``to`` are the holders' times
    as their entries give them; ``to`` None is now, and ``from`` at the
    start is the block's ``baseline`` (None without one: from the horizon,
    which moves with the clock, so it isn't written).

    A row inside a holder's window (from its ``acquired_at``'s millisecond
    up to :meth:`Selection.until`: the window :func:`unattributed` uses) is
    in that holder's period: an action by someone other than the holder
    while it held the board. Otherwise it is in the gap after the newest
    holder acquired at or before it. Each row is in exactly one period, so
    the counts summed over the periods are ``actions_since``'s.

    Rows at an unknown time (``at`` None) are in one more period, last:
    from the start to now, not ``during``, with ``time_unknown`` true (a
    key no other period has).

    Newest first, only the periods with actions, each ``{"from", "to",
    "during", "actions"}``; ``actions`` is shaped as ``actions_since``
    (:func:`group_actions`).

    With ``before_listed`` (``selection.holders`` are only the newest
    holders): also returns the actions of the first period, before the
    oldest of them, shaped as ``actions_since``, instead of that period
    (which would span the holders left out).
    """
    holders = sorted(selection.holders, key=lambda c: c.id)  # oldest first
    windows = [
        (floor_ms(c.acquired_at or selection.start), selection.until(c))
        for c in holders
    ]
    starts = [w[0] for w in windows]
    # The latest end so far, for the walk back (bisected, so the cost
    # grows with rows plus holders, as in unattributed).
    reach = list(accumulate((w[1] for w in windows), max))
    holding_now = bool(holders) and selection.ends[holders[-1].id] is None
    # Slot 2*i+1: holder i's window; slot 2*i: the gap before holder i;
    # slot 2*len(holders): the gap after the newest holder.
    placed: dict[int, list[Row]] = {}
    undated: list[Row] = []
    for row in rows:
        if row.at is None:
            undated.append(row)
            continue
        k = bisect_right(starts, row.at)  # holders acquired at or before it
        slot = 2 * k
        i = k - 1
        while i >= 0 and reach[i] >= row.at:  # the newest window wins
            if windows[i][1] >= row.at:
                slot = 2 * i + 1
                break
            i -= 1
        if slot == 2 * len(holders) and holding_now:
            slot -= 1  # after a holder holding now: not expected
        placed.setdefault(slot, []).append(row)

    def bounds(slot: int) -> tuple[Optional[str], Optional[str], bool]:
        i, during = divmod(slot, 2)
        if during:
            claim = holders[i]
            end = selection.ends[claim.id]
            return timeutil.iso(claim.acquired_at), timeutil.iso(end), True
        before = selection.ends[holders[i - 1].id] if i > 0 else selection.baseline
        after = holders[i].acquired_at if i < len(holders) else None
        return timeutil.iso(before), timeutil.iso(after), False

    before = placed.pop(0, []) if before_listed else []
    periods = []
    for slot in sorted(placed, reverse=True):
        start, end, during = bounds(slot)
        periods.append(
            {
                "from": start,
                "to": end,
                "during": during,
                "actions": group_actions(placed[slot]),
            }
        )
    if undated:
        periods.append(
            {
                "from": timeutil.iso(selection.baseline),
                "to": None,
                "during": False,
                "time_unknown": True,
                "actions": group_actions(undated),
            }
        )
    if before_listed:
        return periods, group_actions(before)
    return periods


def holder_entry(
    claim: Claim,
    end: Optional[datetime],
    caps: Caps,
    *,
    observed: bool,
    changes: Optional[Sequence[CustodyChange]] = None,
) -> dict:
    """One ``holders_since`` entry, its texts cut to ``caps``.

    The keys: agent_name, custody_id, reason, acquired_at, ended_at, ended,
    statement, and ``note`` when it ended without a statement. With
    ``observed``, a released claim also has the state recorded at its
    release. With ``changes`` (not None), ``changes`` lists them in full
    (:meth:`CustodyChange.custody_dict`), as full mode shows them; compact
    mode adds its own form (:func:`compact_block`).
    """
    ended = claim_ended(claim, end)
    entry = {
        "agent_name": truncate(claim.agent_name, caps.agent_name),
        "custody_id": truncate(claim.custody_id, caps.custody_id, _ID_TAIL_BYTES),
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
    if changes is not None:
        entry["changes"] = [change.custody_dict() for change in changes]
    return entry


def compact_change(change: CustodyChange) -> dict:
    """A declared change as a compact block lists it: its category and
    its texts cut to COMPACT_CAPS; ``revert_hint`` only when there is one,
    and no time (get_custody has both)."""
    out = {
        "category": change.category,
        "description": truncate(change.description, COMPACT_CAPS.change_description),
    }
    if change.revert_hint:
        out["revert_hint"] = truncate(
            change.revert_hint, COMPACT_CAPS.change_revert_hint
        )
    return out


def _observed_text(part: object, key: str, cap: int, tail: int = 0) -> Optional[str]:
    value = part.get(key) if isinstance(part, dict) else None
    return truncate(value, cap, tail) if isinstance(value, str) else None


def compact_observed(observed: Optional[dict]) -> Optional[dict]:
    """A holder's observed state (ResourceManager.observed_state), compact.

    The keys: ``power`` (its state), ``sdwire`` (the card's position),
    ``image_flashed`` (the image's name), ``relays`` (up to two
    ``[purpose, state]`` pairs) and ``relays_more`` (how many more).
    get_custody full has the rest.
    """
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
        "relays": [
            [
                _observed_text(
                    r,
                    "purpose",
                    _OBSERVED_PURPOSE_BYTES,
                    _OBSERVED_PURPOSE_TAIL_BYTES,
                ),
                _observed_text(r, "state", _OBSERVED_STATE_BYTES),
            ]
            for r in relays[:_OBSERVED_RELAYS]
        ],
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
    """The warning about the board's most recent ended claim (#84 §3).

    There is one when that claim ended without a statement, or was released
    as not functional; otherwise None. With ``yours``, the claim was the
    caller's own, and the warning says so instead of naming its agent.
    ``caps.warning_agent`` 0 leaves the agent name out.
    """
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
    """The compact block without activity.

    It is ``head``, plus a ``warning`` cut to UNCHANGED_CAPS when there is
    one. It is shorter than CUSTODY_UNCHANGED_MAX_CHARS whatever the texts.
    ``yours``: the last ended claim was the caller's. Without activity it
    always is, except for a tie at the baseline.
    """
    warning = warning_text(last_ended, end, UNCHANGED_CAPS, yours=yours)
    return {**head, "warning": warning} if warning else head


def compact_action(entry: dict) -> dict:
    """An ``actions_since`` entry cut to COMPACT_CAPS. The actor keeps its
    most frequent labels; the rest are summed as ``other``."""
    counts = entry["counts"]
    kept = COMPACT_CAPS.counts_kept
    if len(counts) > kept:
        top = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
        counts = dict(sorted(top[:kept]))
        counts["other"] = sum(n for _, n in top[kept:])
    out = {
        "actor": truncate(entry["actor"], COMPACT_CAPS.actor, _ID_TAIL_BYTES),
        "counts": counts,
    }
    for key in VIA_KEYS:
        if key in entry:
            out[key] = truncate(entry[key], COMPACT_CAPS.via)
    return out


def compact_block(
    head: dict,
    last_ended: Optional[Claim],
    ends: dict,
    holders: list[Claim],
    actions: list[dict],
    fingerprint: Optional[dict],
    *,
    yours: bool = False,
    holder_count: Optional[int] = None,
    changes: Optional[Mapping[int, Sequence[CustodyChange]]] = None,
) -> dict:
    """The compact block with activity (#84 §3), at most
    CUSTODY_COMPACT_MAX_BYTES.

    Texts are cut to COMPACT_CAPS; at most 5 holders (newest first, the
    newest with its compact observed state). A listed holder that declared
    changes (``changes``: by claim id) has ``changes``, a list of
    :func:`compact_change`; one that declared none has no such key, so a
    block in which no listed holder declared any is exactly the block
    without the feature. While still too big: turn the holders' change
    lists into their counts (an int: get_custody has the texts), oldest
    holder first, before dropping any holder; then drop the oldest
    holders (keeping one, the largest parts), then trailing actors
    (keeping one; ``actions_more`` says so), then replace the fingerprint
    by its key count. After each of those steps a holder left with a
    count gets its texts back, newest holder first, where they fit. What
    is left fits (see COMPACT_CAPS). ``ends``: each claim's end by id;
    ``yours``: ``last_ended`` is the caller's own claim. ``holder_count``:
    how many holders there are (default: ``len(holders)``); ``holders``
    needs only the newest.
    """
    total = len(holders) if holder_count is None else holder_count
    last_end = ends.get(last_ended.id) if last_ended else None
    warning = warning_text(last_ended, last_end, COMPACT_CAPS, yours=yours)
    entries = [
        holder_entry(c, ends[c.id], COMPACT_CAPS, observed=False)
        for c in holders[:CUSTODY_COMPACT_MAX_HOLDERS]
    ]
    if entries and holders[0].has_statement:
        entries[0]["observed"] = compact_observed(holders[0].release_observed)
    # Each listed holder's change texts, by its index in ``entries``.
    texts = {}
    for i, claim in enumerate(holders[: len(entries)]):
        declared = (changes or {}).get(claim.id) or []
        if declared:
            # All of them, so that a count never under-reports.
            texts[i] = [compact_change(c) for c in declared]
            entries[i]["changes"] = texts[i]
    shown_actions = [compact_action(a) for a in actions]
    shown_fingerprint: object = fingerprint

    def render() -> dict:
        block = dict(head)
        if warning:
            block["warning"] = warning
        block["holders_since"] = entries
        if total > len(entries):
            block["holders_more"] = f"+{total - len(entries)} more: get_custody"
        block["actions_since"] = shown_actions
        if len(actions) > len(shown_actions):
            hidden = len(actions) - len(shown_actions)
            block["actions_more"] = f"+{hidden} more: get_custody"
        block["last_fingerprint"] = shown_fingerprint
        return block

    def too_big() -> bool:
        return compact_size(render()) > CUSTODY_COMPACT_MAX_BYTES

    def restore_texts() -> None:
        for i, entry in enumerate(entries):  # newest first
            if isinstance(entry.get("changes"), int):
                entry["changes"] = texts[i]
                if too_big():
                    entry["changes"] = len(texts[i])

    for i in sorted(texts, reverse=True):  # oldest listed holder first
        if not too_big():
            break
        entries[i]["changes"] = len(texts[i])
    while too_big() and len(entries) > 1:
        entries.pop()
    restore_texts()
    while too_big() and len(shown_actions) > 1:
        shown_actions.pop()
    restore_texts()
    if too_big() and fingerprint:
        shown_fingerprint = f"{len(fingerprint)} keys: get_custody"
        restore_texts()
    return render()


def custody_block(
    selection: Selection,
    rows: list[Row],
    *,
    full: bool,
    changes: Optional[Mapping[int, Sequence[CustodyChange]]] = None,
    max_holders: Optional[int] = None,
) -> dict:
    """The custody block (:meth:`ResourceManager.get_custody`) from the
    chosen claims and the counted rows. Rows made under an own claim or a
    listed holder's claim are dropped (:func:`unattributed`). ``changes``:
    the holders' declared changes by claim id (#86); in full mode every
    holder has ``changes`` (``[]`` without any), in compact mode see
    :func:`compact_block`. Full mode also has ``actions_by_period``
    (:func:`actions_by_period`), the same counted rows as ``actions_since``
    placed between and during the holders; compact blocks don't. With
    ``max_holders`` (full mode), only the newest that many holders are
    listed; when some are left out, ``holders_omitted`` says how many and
    ``actions_before_listed`` has the actions before the oldest listed
    one (:meth:`ResourceManager.get_custody`)."""
    changes = changes or {}
    sel = selection
    counted = unattributed(rows, [*sel.own, *sel.holders], sel)
    actions = group_actions(counted)
    activity = sel.holder_count > 0 or bool(actions) or not sel.history_complete
    ends = sel.ends
    last_ended = max(
        (c for c in sel.claims if ends[c.id] is not None),
        key=lambda c: c.id,
        default=None,
    )
    last_released = max(
        (c for c in sel.claims if c.has_statement), key=lambda c: c.id, default=None
    )
    fingerprint = last_released.release_fingerprint if last_released else None
    last_end = ends[last_ended.id] if last_ended else None
    yours = (
        sel.custody is not None
        and last_ended is not None
        and last_ended.custody_id == sel.custody
    )
    head = {
        "activity_since_your_release": activity,
        "baseline": timeutil.iso(sel.baseline),
        "history_complete": sel.history_complete,
    }
    if full:
        block = dict(head)
        warning = warning_text(last_ended, last_end, FULL_CAPS, yours=yours)
        if warning:
            block["warning"] = warning
        listed = sel.holders[:max_holders] if max_holders else sel.holders
        omitted = sel.holder_count - len(listed)
        block["holders_since"] = [
            holder_entry(
                c, ends[c.id], FULL_CAPS, observed=True, changes=changes.get(c.id, [])
            )
            for c in listed
        ]
        if omitted > 0:
            block["holders_omitted"] = omitted
        block["actions_since"] = actions
        if omitted > 0:
            periods, before = actions_by_period(
                counted, replace(sel, holders=listed), before_listed=True
            )
            block["actions_by_period"] = periods
            block["actions_before_listed"] = before
        else:
            block["actions_by_period"] = actions_by_period(counted, sel)
        block["last_fingerprint"] = fingerprint
        return block
    if not activity:
        return unchanged_block(head, last_ended, last_end, yours)
    return compact_block(
        head,
        last_ended,
        ends,
        sel.holders,
        actions,
        fingerprint,
        yours=yours,
        holder_count=sel.holder_count,
        changes=changes,
    )
