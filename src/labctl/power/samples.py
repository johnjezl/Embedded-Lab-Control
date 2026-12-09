"""
Stored power samples (#94 part 2, D017).

The monitor daemon's power poller (:mod:`labctl.power.poller`) reads every
metered plug outlet and stores the readings here, one row per board on
the outlet. MCP ``power_samples`` summarizes a board's readings over a
window: energy in joules, mean/min/max watts, and how much of the window
the readings cover. ``power_watch`` raises a board's outlet to the watch
rate for a while.

The poller writes a heartbeat row; when it is missing or stale there is
no poller, and a window without readings says so instead of looking like
a window nobody drew power in.
"""

from __future__ import annotations

import json
import math
import os
import socket
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Iterable, Optional

from labctl.core import timeutil
from labctl.power.base import MeteringNotSupportedError, PowerReading

if TYPE_CHECKING:
    from labctl.core.database import Database
    from labctl.core.manager import ResourceManager
    from labctl.core.models import SBC

#: The poller refreshes its heartbeat this often.
HEARTBEAT_SECONDS = 5.0
#: A heartbeat older than this means no poller is running.
POLLER_STALE_SECONDS = 30.0
#: The longest window power_samples summarizes.
MAX_WINDOW = timedelta(days=7)
#: The most gaps a summary lists (the longest ones).
MAX_GAPS_LISTED = 20
#: The most points ``include_samples`` returns.
MAX_POINTS = 2000


class NoPollerError(RuntimeError):
    """No power poller is running, and the window has no readings."""


class InvalidWindowError(ValueError):
    """The window's times are missing, unreadable or out of order."""


@dataclass(frozen=True)
class Sample:
    """One stored reading of a board's outlet."""

    measured_at: datetime
    watts: float
    volts: Optional[float] = None
    amps: Optional[float] = None
    outlet_on: Optional[bool] = None


# --- writes (the poller) ---------------------------------------------------


def insert_samples(db: "Database", rows: Iterable[tuple[int, PowerReading]]) -> int:
    """Store readings, each as ``(sbc_id, reading)``. A reading of a board
    deleted since it was taken is skipped (the poller re-reads the boards
    every few seconds), so one stale row can't fail the whole batch.
    Returns the count stored."""
    values = [
        (
            sbc_id,
            timeutil.to_db(r.measured_at),
            r.watts,
            r.volts,
            r.amps,
            None if r.outlet_on is None else int(r.outlet_on),
            sbc_id,
        )
        for sbc_id, r in rows
    ]
    if not values:
        return 0
    with db.connect() as conn:
        cursor = conn.executemany(
            "INSERT INTO power_samples"
            " (sbc_id, measured_at, watts, volts, amps, outlet_on)"
            " SELECT ?, ?, ?, ?, ?, ?"
            " WHERE EXISTS (SELECT 1 FROM sbcs WHERE id = ?)",
            values,
        )
        return cursor.rowcount


def prune_samples(
    db: "Database", retention_days: int, now: Optional[datetime] = None
) -> int:
    """Delete samples older than ``retention_days`` (0 keeps them all) and
    watches that ended before then. Returns the samples deleted."""
    if not retention_days:
        return 0
    cutoff = timeutil.to_db((now or timeutil.now()) - timedelta(days=retention_days))
    with db.connect() as conn:
        deleted = conn.execute(
            "DELETE FROM power_samples WHERE measured_at < ?", (cutoff,)
        ).rowcount
        conn.execute("DELETE FROM power_watches WHERE expires_at < ?", (cutoff,))
    return deleted


#: This process's poller identity in the heartbeat row. A pid alone isn't
#: one: a container sharing the host's name has its own pid numbers.
PROCESS_INSTANCE = uuid.uuid4().hex


def write_heartbeat(
    db: "Database",
    started_at: datetime,
    status: dict[str, Any],
    now: Optional[datetime] = None,
    instance: str = PROCESS_INSTANCE,
) -> None:
    """Record that the poller ``instance`` (this process's) is alive, with
    its state."""
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO power_poller"
            " (id, instance, pid, hostname, started_at, heartbeat_at, status_json)"
            " VALUES (1, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(id) DO UPDATE SET instance = excluded.instance,"
            " pid = excluded.pid, hostname = excluded.hostname,"
            " started_at = excluded.started_at,"
            " heartbeat_at = excluded.heartbeat_at,"
            " status_json = excluded.status_json",
            (
                instance,
                os.getpid(),
                socket.gethostname(),
                timeutil.to_db(started_at),
                timeutil.to_db(now or timeutil.now()),
                json.dumps(status, sort_keys=True),
            ),
        )


def claim_heartbeat(
    db: "Database",
    started_at: datetime,
    status: dict[str, Any],
    now: Optional[datetime] = None,
    instance: str = PROCESS_INSTANCE,
) -> bool:
    """Write ``instance``'s heartbeat if the row is free: absent, stale, or
    already its own. Checked and written in one write transaction, so two
    pollers starting together can't both win. A fresh heartbeat of another
    instance is always respected, whatever its pid looks like from here
    (after a crash the next poller waits up to POLLER_STALE_SECONDS; a
    clean stop clears the row). False: another live poller holds it (the
    caller must not sample)."""
    at = now or timeutil.now()
    with db.write_transaction() as conn:
        row = conn.execute(
            "SELECT instance, heartbeat_at FROM power_poller WHERE id = 1"
        ).fetchone()
        if row is not None and row["instance"] != instance:
            beat = timeutil.from_db(row["heartbeat_at"])
            if beat is not None and (at - beat).total_seconds() <= (
                POLLER_STALE_SECONDS
            ):
                return False
        write_heartbeat(db, started_at, status, now=at, instance=instance)
    return True


def clear_heartbeat(db: "Database", instance: str = PROCESS_INSTANCE) -> None:
    """Remove ``instance``'s heartbeat when its poller stops, so readers
    learn at once that no poller is running. Another's is kept."""
    with db.connect() as conn:
        conn.execute(
            "DELETE FROM power_poller WHERE id = 1 AND instance = ?", (instance,)
        )


# --- poller state ----------------------------------------------------------


def poller_status(db: "Database", now: Optional[datetime] = None) -> dict[str, Any]:
    """Whether a poller is running (a fresh heartbeat), and its state.

    Returns ``running``, ``heartbeat_at`` and ``started_at`` (ISO, or None
    without a heartbeat), ``pid``, ``hostname`` and the poller's
    ``status`` (``boards``: each board's sampling state).
    """
    row = db.execute_one(
        "SELECT instance, pid, hostname, started_at, heartbeat_at, status_json"
        " FROM power_poller WHERE id = 1"
    )
    if row is None:
        return {"running": False, "heartbeat_at": None, "started_at": None}
    heartbeat = timeutil.from_db(row["heartbeat_at"])
    age = ((now or timeutil.now()) - heartbeat).total_seconds() if heartbeat else None
    try:
        status = json.loads(row["status_json"] or "{}")
    except ValueError:
        status = {}
    return {
        "running": age is not None and age <= POLLER_STALE_SECONDS,
        "heartbeat_at": timeutil.iso(heartbeat),
        "started_at": timeutil.db_iso(row["started_at"]),
        "instance": row["instance"],
        "pid": row["pid"],
        "hostname": row["hostname"],
        "status": status if isinstance(status, dict) else {},
    }


def other_poller_running(
    db: "Database", instance: str = PROCESS_INSTANCE
) -> Optional[str]:
    """``"<host> pid <pid>"`` when another poller instance has a fresh
    heartbeat (a second monitor daemon must not sample too), else None."""
    status = poller_status(db)
    if not status["running"] or status.get("instance") == instance:
        return None
    return f"{status.get('hostname')} pid {status.get('pid')}"


# --- watches ---------------------------------------------------------------


def add_watch(
    db: "Database",
    sbc_id: int,
    minutes: float,
    requested_by: Optional[str],
    now: Optional[datetime] = None,
) -> datetime:
    """Watch a board's outlet for ``minutes`` from now; returns when the
    watch ends. A longer watch already running is left to run."""
    start = now or timeutil.now()
    expires = start + timedelta(minutes=minutes)
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO power_watches (sbc_id, requested_by, started_at, expires_at)"
            " VALUES (?, ?, ?, ?)",
            (sbc_id, requested_by, timeutil.to_db(start), timeutil.to_db(expires)),
        )
    return max(expires, watch_ends(db, sbc_id, start) or expires)


def stop_watches(
    db: "Database",
    sbc_id: int,
    now: Optional[datetime] = None,
    requested_by: Optional[str] = None,
) -> int:
    """End the running watches on a board now: those ``requested_by``
    asked for, or every one when it is None. Returns how many.

    The caller's ``labctl power measure`` watches
    (``<requested_by>#measure-<pid>-<start>``) are ended too, but only once their
    process is gone (a measure killed with SIGKILL leaves its watch
    behind); a measure still running keeps its watch. The pid is checked
    on this host, where measure runs (it uses the database directly)."""
    at = timeutil.to_db(now or timeutil.now())
    sql = "UPDATE power_watches SET expires_at = ? WHERE sbc_id = ? AND expires_at > ?"
    params: tuple = (at, sbc_id, at)
    with db.connect() as conn:
        if requested_by is None:
            return conn.execute(sql, params).rowcount
        stopped = conn.execute(
            sql + " AND requested_by IS ?", params + (requested_by,)
        ).rowcount
        prefix = f"{requested_by}#measure-"
        rows = conn.execute(
            "SELECT id, requested_by FROM power_watches"
            " WHERE sbc_id = ? AND expires_at > ? AND substr(requested_by, 1, ?) = ?",
            (sbc_id, at, len(prefix), prefix),
        ).fetchall()
        for row in rows:
            if not _measure_alive(row["requested_by"][len(prefix) :]):
                stopped += conn.execute(
                    "UPDATE power_watches SET expires_at = ? WHERE id = ?",
                    (at, row["id"]),
                ).rowcount
        return stopped


def _process_start(pid: int) -> Optional[str]:
    """The process's start time in clock ticks since boot (Linux
    ``/proc/<pid>/stat`` field 22), or None where it can't be read. With
    the pid it tells a process from a later one reusing its pid."""
    try:
        with open(f"/proc/{pid}/stat", encoding="ascii", errors="replace") as f:
            stat = f.read()
    except OSError:
        return None
    # The command name (field 2) is in parentheses and may hold spaces.
    fields = stat.rpartition(")")[2].split()
    return fields[19] if len(fields) > 19 else None


def measure_watch_id(actor: str) -> str:
    """The watch identity of this ``labctl power measure`` process:
    ``<actor>#measure-<pid>-<start>`` (start: the process's start time,
    0 where unknown), so ending it leaves the actor's other watches alone,
    and a stop can tell a measure still running from one that left its
    watch behind."""
    pid = os.getpid()
    return f"{actor}#measure-{pid}-{_process_start(pid) or 0}"


def _measure_alive(text: str) -> bool:
    """Whether the measure process named by ``<pid>-<start>`` still runs on
    this host: the pid exists and, when both are known, started at that
    time (a later process may have reused the pid). Unreadable counts as
    gone. Without a start time (``-0``: ``/proc`` unreadable, e.g. mounted
    with ``hidepid``) any process holding the pid counts as the measure,
    so a reused pid keeps a killed measure's watch until it expires
    (max_watch_minutes at most)."""
    pid_text, _, start = text.partition("-")
    try:
        pid = int(pid_text)
    except ValueError:
        return False
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:  # another user's process
        pass
    now_start = _process_start(pid)
    if start in ("", "0") or now_start is None:
        return True
    return now_start == start


def watch_end_for(db: "Database", sbc_id: int, requested_by: str) -> Optional[datetime]:
    """When ``requested_by``'s last watch on the board ends (or ended: a
    stop sets it to the stop time), or None without one."""
    row = db.execute_one(
        "SELECT MAX(expires_at) AS ends FROM power_watches"
        " WHERE sbc_id = ? AND requested_by IS ?",
        (sbc_id, requested_by),
    )
    return timeutil.from_db(row["ends"]) if row and row["ends"] else None


def watch_ends(
    db: "Database", sbc_id: int, now: Optional[datetime] = None
) -> Optional[datetime]:
    """When the board's last running watch ends, or None if none runs."""
    row = db.execute_one(
        "SELECT MAX(expires_at) AS ends FROM power_watches"
        " WHERE sbc_id = ? AND expires_at > ?",
        (sbc_id, timeutil.to_db(now or timeutil.now())),
    )
    return timeutil.from_db(row["ends"]) if row and row["ends"] else None


def watched_sbc_ids(db: "Database", now: Optional[datetime] = None) -> set[int]:
    """The boards with a watch running now."""
    rows = db.execute(
        "SELECT DISTINCT sbc_id FROM power_watches WHERE expires_at > ?",
        (timeutil.to_db(now or timeutil.now()),),
    )
    return {r["sbc_id"] for r in rows}


# --- reads -----------------------------------------------------------------


def fetch_samples(
    db: "Database", sbc_id: int, since: datetime, until: datetime
) -> list[Sample]:
    """The board's samples in ``[since, until]``, plus the last one before
    and the first one after (to carry the window's edges), oldest first."""
    lo, hi = timeutil.to_db(since), timeutil.to_db(until)
    cols = "measured_at, watts, volts, amps, outlet_on"
    with db.snapshot() as conn:
        before = conn.execute(
            f"SELECT {cols} FROM power_samples WHERE sbc_id = ? AND measured_at < ?"
            " ORDER BY measured_at DESC LIMIT 1",
            (sbc_id, lo),
        ).fetchall()
        inside = conn.execute(
            f"SELECT {cols} FROM power_samples"
            " WHERE sbc_id = ? AND measured_at >= ? AND measured_at <= ?"
            " ORDER BY measured_at",
            (sbc_id, lo, hi),
        ).fetchall()
        after = conn.execute(
            f"SELECT {cols} FROM power_samples WHERE sbc_id = ? AND measured_at > ?"
            " ORDER BY measured_at LIMIT 1",
            (sbc_id, hi),
        ).fetchall()
    return [
        Sample(
            measured_at=timeutil.from_db(r["measured_at"]),
            watts=r["watts"],
            volts=r["volts"],
            amps=r["amps"],
            outlet_on=None if r["outlet_on"] is None else bool(r["outlet_on"]),
        )
        for r in [*before, *inside, *after]
    ]


#: Readings inside a window needed before their own spacing is trusted.
MIN_SPACED_READINGS = 5
#: The longest reading spacing taken to be a sampling interval (above it,
#: a spacing is an outage, not an interval).
MAX_TRUSTED_INTERVAL = 60.0


def _max_gap(
    samples: list[Sample], start: datetime, end: datetime, interval: float
) -> float:
    """The coverage gap limit for these readings: from the poller's
    interval now, or, when they were taken under an earlier, longer
    interval, from their own spacing: the median spacing of the readings
    inside the window (the edge readings outside it may be an outage
    apart), with at least MIN_SPACED_READINGS of them, and at most
    MAX_TRUSTED_INTERVAL."""
    inside = [s.measured_at for s in samples if start <= s.measured_at <= end]
    limit = max_gap_seconds(interval)
    if len(inside) < MIN_SPACED_READINGS:
        return limit
    spacing = sorted((b - a).total_seconds() for a, b in zip(inside, inside[1:]))
    median = min(spacing[len(spacing) // 2], MAX_TRUSTED_INTERVAL)
    return max(limit, max_gap_seconds(median))


def max_gap_seconds(sample_interval_seconds: float) -> float:
    """The longest time between two readings that still counts as covered:
    three baseline intervals (a reading may be late when watched outlets
    on the strip take its slots), and never under 2 s."""
    return max(3.0 * sample_interval_seconds, 2.0)


def summarize(
    samples: list[Sample],
    since: datetime,
    until: datetime,
    max_gap: float,
) -> dict[str, Any]:
    """Energy and coverage of ``[since, until]`` from samples sorted oldest
    first (which may include one before and one after the window).

    Two consecutive readings no more than ``max_gap`` seconds apart cover
    the time between them, with power taken as changing linearly from one
    to the other (trapezoids), clipped to the window. Time not covered is
    a gap. ``energy_joules`` is over the covered time only, and
    ``mean_watts`` is that energy over the covered time; both are None
    when nothing is covered. ``min_watts``/``max_watts`` and
    ``sample_count`` are of the readings inside the window.
    """
    window = (until - since).total_seconds()
    energy = 0.0
    covered: list[tuple[datetime, datetime]] = []
    for a, b in zip(samples, samples[1:]):
        span = (b.measured_at - a.measured_at).total_seconds()
        if span <= 0 or span > max_gap:
            continue
        start = max(a.measured_at, since)
        end = min(b.measured_at, until)
        if end <= start:
            continue

        def watts_at(t: datetime) -> float:
            frac = (t - a.measured_at).total_seconds() / span
            return a.watts + (b.watts - a.watts) * frac

        seconds = (end - start).total_seconds()
        energy += (watts_at(start) + watts_at(end)) / 2.0 * seconds
        covered.append((start, end))

    covered_seconds = sum((e - s).total_seconds() for s, e in covered)
    gaps = _gaps(covered, since, until)
    inside = [s for s in samples if since <= s.measured_at <= until]
    watts = [s.watts for s in inside]
    return {
        "window_seconds": round(window, 3),
        "sample_count": len(inside),
        "covered_seconds": round(covered_seconds, 3),
        "coverage": round(covered_seconds / window, 4) if window > 0 else 0.0,
        "energy_joules": round(energy, 3) if covered else None,
        "mean_watts": round(energy / covered_seconds, 3) if covered else None,
        "min_watts": min(watts) if watts else None,
        "max_watts": max(watts) if watts else None,
        "first_sample_at": timeutil.iso(inside[0].measured_at) if inside else None,
        "last_sample_at": timeutil.iso(inside[-1].measured_at) if inside else None,
        "gap_count": len(gaps),
        "longest_gap_seconds": (round(max(g[2] for g in gaps), 3) if gaps else 0.0),
        "gaps": [
            {"start": timeutil.iso(s), "end": timeutil.iso(e), "seconds": round(d, 3)}
            for s, e, d in sorted(gaps, key=lambda g: -g[2])[:MAX_GAPS_LISTED]
        ],
    }


def _gaps(
    covered: list[tuple[datetime, datetime]], since: datetime, until: datetime
) -> list[tuple[datetime, datetime, float]]:
    """The stretches of ``[since, until]`` that ``covered`` (sorted, not
    overlapping) leaves out."""
    gaps = []
    cursor = since
    for start, end in covered:
        if start > cursor:
            gaps.append((cursor, start, (start - cursor).total_seconds()))
        cursor = max(cursor, end)
    if until > cursor:
        gaps.append((cursor, until, (until - cursor).total_seconds()))
    return gaps


def points(
    samples: list[Sample], since: datetime, until: datetime, limit: int
) -> tuple[list[dict[str, Any]], Optional[float]]:
    """The readings inside the window as ``{"at", "watts"}`` points. Past
    ``limit`` they are averaged into ``limit`` equal-time buckets (each
    point's ``at`` is its bucket's start); the bucket length in seconds
    is returned with them (None when not averaged)."""
    inside = [s for s in samples if since <= s.measured_at <= until]
    if len(inside) <= limit:
        return [
            {"at": timeutil.iso(s.measured_at), "watts": s.watts} for s in inside
        ], None
    width = (until - since).total_seconds() / limit
    buckets: dict[int, list[float]] = {}
    for s in inside:
        i = min(int((s.measured_at - since).total_seconds() / width), limit - 1)
        buckets.setdefault(i, []).append(s.watts)
    return [
        {
            "at": timeutil.iso(since + timedelta(seconds=i * width)),
            "watts": round(sum(w) / len(w), 3),
        }
        for i, w in sorted(buckets.items())
    ], width


def parse_window(
    since: Optional[str], until: Optional[str], now: datetime
) -> tuple[datetime, datetime, bool]:
    """The window from ISO-8601 text (UTC without an offset). ``until``
    defaults to now, and one later than now is clipped to now (the third
    value says it was). Raises InvalidWindowError."""
    if not since:
        raise InvalidWindowError("since is required (ISO-8601, e.g. server_time)")
    start = timeutil.from_db(since)
    if start is None:
        raise InvalidWindowError(f"since isn't an ISO-8601 time: {since!r}")
    if start >= now:
        raise InvalidWindowError(
            f"since must be before labctl's time now ({timeutil.iso(now)})"
        )
    end = now if not until else timeutil.from_db(until)
    if end is None:
        raise InvalidWindowError(f"until isn't an ISO-8601 time: {until!r}")
    clipped = end > now
    end = min(end, now)
    if end <= start:
        raise InvalidWindowError("until must be after since")
    if end - start > MAX_WINDOW:
        raise InvalidWindowError(
            f"the window is longer than {MAX_WINDOW.days} days; ask for less"
        )
    return start, end, clipped


def sbc_window(
    manager: "ResourceManager",
    sbc: "SBC",
    since: Optional[str],
    until: Optional[str],
    *,
    sample_interval_seconds: float,
    include_samples: bool = False,
    max_samples: int = 200,
) -> dict[str, Any]:
    """MCP ``power_samples``: a board's stored readings over a window.

    Raises:
        NoPowerPlugError: the board has no plug.
        InvalidWindowError: the window is unreadable or out of range.
        NoPollerError: no poller is running and the window has no readings.
        MeteringNotSupportedError: the poller found the outlet can't meter,
            and the window has no readings.
    """
    from labctl.power.metering import NoPowerPlugError

    plug = sbc.power_plug
    if plug is None:
        raise NoPowerPlugError(f"No power plug assigned to '{sbc.name}'")
    now = timeutil.now()
    start, end, clipped = parse_window(since, until, now)
    status = poller_status(manager.db, now)
    # The poller that sampled may run with another config file than this
    # process (the monitor daemon's): its heartbeat says what it used.
    interval = _poller_config(status).get(
        "sample_interval_seconds", sample_interval_seconds
    )
    samples = fetch_samples(manager.db, sbc.id, start, end)
    summary = summarize(samples, start, end, _max_gap(samples, start, end, interval))
    board_state = status.get("status", {}).get("boards", {}).get(sbc.name)
    if summary["sample_count"] == 0 and summary["covered_seconds"] == 0:
        if not status["running"]:
            raise NoPollerError(
                "no power poller running (the monitor daemon samples power): "
                f"there are no readings of '{sbc.name}' in this window"
            )
        if isinstance(board_state, dict) and board_state.get("state") == (
            "not_metering"
        ):
            raise MeteringNotSupportedError(
                board_state.get("message")
                or f"The plug outlet of '{sbc.name}' can't be metered"
            )
    sharers = manager.sbcs_sharing_hardware(
        plug=(plug.plug_type.value, plug.address, plug.plug_index)
    )
    result: dict[str, Any] = {
        "sbc_name": sbc.name,
        "since": timeutil.iso(start),
        "until": timeutil.iso(end),
        **summary,
        "server_time": timeutil.iso(timeutil.now()),
        "plug": {
            "type": plug.plug_type.value,
            "address": plug.address,
            "index": plug.plug_index,
        },
        "poller": {
            "running": status["running"],
            "heartbeat_at": status["heartbeat_at"],
            "sampling": board_state,
        },
    }
    if clipped:
        result["until_clipped"] = True
    pending = (
        _pending_seconds(
            samples, end, now, interval, _board_period(board_state, interval)
        )
        if status["running"]
        and isinstance(board_state, dict)
        and board_state.get("state") == "sampling"
        else 0
    )
    if pending:
        result["readings_pending"] = True
        result["note"] = (
            "the window ended moments ago and its last readings are still to "
            f"come: ask again in about {pending:g} s for its end to be covered"
        )
    shared = sorted(set(sharers) - {sbc.name})
    if shared:
        result["outlet_shared_with"] = shared
    if not status["running"]:
        result["warning"] = (
            "no power poller running (the monitor daemon samples power): "
            "these are the readings it stored before it stopped"
            + (
                f" (its last heartbeat: {status['heartbeat_at']})"
                if status["heartbeat_at"]
                else ""
            )
        )
    if include_samples:
        pts, bucket = points(samples, start, end, max(1, min(max_samples, MAX_POINTS)))
        result["samples"] = pts
        if bucket is not None:
            result["samples_bucket_seconds"] = round(bucket, 3)
    return result


#: How far back latest_power looks for a board's last reading (a reading
#: older than that is long stale anyway, and the bound keeps the scan small).
LATEST_LOOKBACK = timedelta(minutes=10)


def latest_power(
    manager: "ResourceManager", *, sample_interval_seconds: float
) -> dict[str, Any]:
    """Every plugged board's latest stored reading, for the dashboard and
    REST ``GET /power/latest`` (#94 part 3). It reads only the database,
    never a plug: the poller already reads every metered outlet, and the
    strip's query budget is shared with switching.

    Returns ``server_time``, ``poller`` (``running``, ``heartbeat_at``) and
    ``boards``: for each board with a plug, ``watts`` (None without a
    fresh reading), ``measured_at`` and ``age_seconds`` of its last reading
    in the past 10 minutes (None without one), ``fresh`` (taken within
    three baseline intervals, the limit power_samples counts as covered),
    ``outlet_on``, ``watched`` and ``state`` (the poller's sampling state
    for it: ``sampling``, ``not_metering``, ``error``..., or None).
    """
    now = timeutil.now()
    status = poller_status(manager.db, now)
    interval = _poller_config(status).get(
        "sample_interval_seconds", sample_interval_seconds
    )
    fresh_limit = max_gap_seconds(interval)
    lookback = timeutil.to_db(now - LATEST_LOOKBACK)
    # The dashboard asks every 5 s per open tab: one query for the plugged
    # boards (list_sbcs loads every relation of every board), then one
    # index seek each for its newest reading (a GROUP BY over the window
    # scans the whole 7-day index instead).
    last: dict[int, Any] = {}
    with manager.db.snapshot() as conn:
        plugged = conn.execute(
            "SELECT s.id, s.name FROM sbcs s JOIN power_plugs p ON p.sbc_id = s.id"
            " ORDER BY s.name"
        ).fetchall()
        for sbc in plugged:
            last[sbc["id"]] = conn.execute(
                "SELECT measured_at, watts, outlet_on FROM power_samples"
                " WHERE sbc_id = ? AND measured_at >= ?"
                " ORDER BY measured_at DESC LIMIT 1",
                (sbc["id"], lookback),
            ).fetchone()
    watched = watched_sbc_ids(manager.db, now)
    states = status.get("status", {}).get("boards", {})
    boards: dict[str, Any] = {}
    for sbc in plugged:
        sbc_id, name = sbc["id"], sbc["name"]
        row = last.get(sbc_id)
        at = timeutil.from_db(row["measured_at"]) if row else None
        age = (now - at).total_seconds() if at else None
        fresh = age is not None and age <= fresh_limit
        state = states.get(name)
        boards[name] = {
            "watts": row["watts"] if fresh else None,
            "measured_at": timeutil.iso(at),
            "age_seconds": None if age is None else round(max(age, 0.0), 1),
            "fresh": fresh,
            "outlet_on": (
                None
                if not fresh or row["outlet_on"] is None
                else bool(row["outlet_on"])
            ),
            "watched": sbc_id in watched,
            "state": state.get("state") if isinstance(state, dict) else None,
        }
    return {
        "server_time": timeutil.iso(timeutil.now()),
        "poller": {
            "running": status["running"],
            "heartbeat_at": status["heartbeat_at"],
        },
        "boards": boards,
    }


def _pending_seconds(
    samples: list[Sample],
    until: datetime,
    now: datetime,
    interval: float,
    period: float,
) -> float:
    """When the window has readings but none after ``until`` yet, and
    ``until`` is so recent that the next one may simply not have been
    taken: how long to wait for it, the board's reading ``period`` after
    its last (in tenths of a second, at least 0.5). 0 otherwise."""
    if not samples or samples[-1].measured_at > until:
        return 0
    if (now - until).total_seconds() >= max_gap_seconds(interval):
        return 0
    due = samples[-1].measured_at + timedelta(seconds=period) - now
    return max(0.5, math.ceil(due.total_seconds() * 10) / 10)


def _board_period(board_state: Any, fallback: float = 0.0) -> float:
    """Seconds between the board's readings, from the rate the poller
    reports for it (watched or not); ``fallback`` without one."""
    if isinstance(board_state, dict):
        rate = board_state.get("rate_hz")
        if isinstance(rate, (int, float)) and not isinstance(rate, bool) and rate > 0:
            return 1.0 / rate
    return fallback


def _poller_config(status: dict[str, Any]) -> dict[str, float]:
    """The sampling config the poller's heartbeat reports (numbers above
    zero only), or {} without one."""
    config = status.get("status", {}).get("config")
    if not isinstance(config, dict):
        return {}
    return {
        k: float(v)
        for k, v in config.items()
        if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0
    }


def sbc_watch(
    manager: "ResourceManager",
    sbc: "SBC",
    minutes: float,
    *,
    max_minutes: int,
    watch_hz: float,
    requested_by: Optional[str] = None,
) -> dict[str, Any]:
    """MCP ``power_watch``: raise a board's outlet to the watch rate for
    ``minutes`` (0 stops its watches now). The change is recorded in the
    activity stream (not counted by device custody: it doesn't touch the
    board)."""
    from labctl.core import audit
    from labctl.power.metering import NoPowerPlugError

    if sbc.power_plug is None:
        raise NoPowerPlugError(f"No power plug assigned to '{sbc.name}'")
    if (
        isinstance(minutes, bool)
        or not isinstance(minutes, (int, float))
        or not math.isfinite(minutes)
    ):
        raise InvalidWindowError("minutes must be a number")
    if minutes < 0:
        raise InvalidWindowError("minutes must be 0 (stop) or more")
    now = timeutil.now()
    status = poller_status(manager.db, now)
    result: dict[str, Any] = {"sbc_name": sbc.name}
    actor = requested_by or audit.current_actor()
    if minutes == 0:
        # Only the caller's: another agent's watch may be timing its
        # benchmark, and power_watch isn't claim-gated.
        stopped = stop_watches(manager.db, sbc.id, now, requested_by=actor)
        others = watch_ends(manager.db, sbc.id, now)
        audit.emit(
            manager.db,
            action="power_unwatch",
            entity_type="sbc",
            entity_id=sbc.id,
            entity_name=sbc.name,
            details={"stopped": stopped},
        )
        result.update(watching=others is not None, stopped=stopped)
        if others is not None:
            result["until"] = timeutil.iso(others)
            result["note"] = (
                "other watches on this board (other callers', or a labctl "
                f"power measure of yours still running) keep running until "
                f"{timeutil.iso(others)}"
            )
    else:
        granted = min(float(minutes), float(max_minutes))
        ends = add_watch(manager.db, sbc.id, granted, actor, now)
        audit.emit(
            manager.db,
            action="power_watch",
            entity_type="sbc",
            entity_id=sbc.id,
            entity_name=sbc.name,
            details={"minutes": granted, "until": timeutil.iso(ends)},
        )
        result.update(
            watching=True,
            until=timeutil.iso(ends),
            watch_hz=_poller_config(status).get("watch_hz", watch_hz),
        )
        if granted < minutes:
            result["note"] = f"watches last at most {max_minutes} minutes"
    result["server_time"] = timeutil.iso(timeutil.now())
    result["poller"] = {
        "running": status["running"],
        "heartbeat_at": status["heartbeat_at"],
    }
    if not status["running"]:
        result["warning"] = (
            "no power poller running (the monitor daemon samples power): "
            "the watch is recorded, but nothing samples the outlet until it runs"
        )
    return result
