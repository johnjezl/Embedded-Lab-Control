"""
Activity stream — structured record of every state-changing action.

Each call to `emit()` writes one row to `audit_log`. The `actor`,
`source` and `agent` fields are pulled from contextvars set by the
originating front-end (CLI, MCP, web, daemon) via the
`activity_context()` context manager. (`audit_log.claim_id` is a
foreign key to claims with no ON DELETE, so nothing writes it: a value
there would stop the claim and its SBC from being deleted. A claim's ID
goes in `details`.)

Hardware actions (power, SDWire, serial, boot tests) are recorded where
every front end's call passes through them, with a :class:`Target`
naming the board.

Daemons log as actor ``daemon:<name>`` with source ``daemon`` (the
monitor is ``daemon:monitor``). ``agent`` is the name an MCP agent gave
(``claim_sbc(agent_name=...)``), so an event can be tied to an agent and
not only to its session ID; it is NULL elsewhere.

See docs/RESOLVED_SPEC_activity_stream.md for the full design.
"""

from __future__ import annotations

import json
import logging
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import timedelta
from typing import TYPE_CHECKING, Any, Callable, Iterable, Iterator, Optional

from labctl.core import timeutil

#: How long activity events are kept, in days. prune_old_events deletes
#: older ones; the claim sweep runs it with this default. Custody
#: (labctl.core.custody) can't see past it.
ACTIVITY_RETENTION_DAYS = 30

if TYPE_CHECKING:
    from labctl.core.database import Database

logger = logging.getLogger(__name__)

DETAILS_MAX_BYTES = 4096
SERIAL_BUFFER_HEAD_TAIL = 256
REDACT_KEYS = frozenset(
    {
        "password",
        "token",
        "api_key",
        "apikey",
        "ssh_key",
        "session_cookie",
        "cookie",
        "authorization",
    }
)
REDACT_PLACEHOLDER = "***"


_actor: ContextVar[str] = ContextVar("labctl_audit_actor", default="internal")
_source: ContextVar[str] = ContextVar("labctl_audit_source", default="internal")
_agent: ContextVar[Optional[str]] = ContextVar("labctl_audit_agent", default=None)


@contextmanager
def activity_context(
    actor: str,
    source: str,
    agent: Optional[str] = None,
) -> Iterator[None]:
    """Set the audit context for the enclosed block.

    Usage at a front-end boundary:

        with activity_context(f"cli:{getuser()}", "cli"):
            main()
    """
    token_a = _actor.set(actor)
    token_s = _source.set(source)
    token_g = _agent.set(agent)
    try:
        yield
    finally:
        _actor.reset(token_a)
        _source.reset(token_s)
        _agent.reset(token_g)


def set_context(
    actor: str,
    source: str,
    agent: Optional[str] = None,
) -> None:
    """Set the audit context for the remainder of this contextvars context.

    Prefer `activity_context()` for scoped changes. Use this at process
    entry (e.g., `main()` in the CLI) where there's no natural exit
    point to pair with.
    """
    _actor.set(actor)
    _source.set(source)
    _agent.set(agent)


def set_agent(agent: Optional[str]) -> None:
    """Name the agent for the rest of the current context (e.g. once an
    MCP tool call has learned it, so the call's own events carry it)."""
    _agent.set(agent)


def current_actor() -> str:
    return _actor.get()


def current_source() -> str:
    return _source.get()


def current_agent() -> Optional[str]:
    return _agent.get()


def _redact(obj: Any) -> Any:
    """Recursively strip sensitive fields from a details payload."""
    if isinstance(obj, dict):
        return {
            k: REDACT_PLACEHOLDER if k.lower() in REDACT_KEYS else _redact(v)
            for k, v in obj.items()
        }
    if isinstance(obj, list):
        return [_redact(v) for v in obj]
    if isinstance(obj, (bytes, bytearray)):
        return _truncate_buffer(bytes(obj))
    return obj


def _truncate_buffer(buf: bytes) -> str:
    """Truncate large binary buffers to head+tail with elision marker."""
    if len(buf) <= 2 * SERIAL_BUFFER_HEAD_TAIL:
        return buf.decode("utf-8", errors="replace")
    head = buf[:SERIAL_BUFFER_HEAD_TAIL].decode("utf-8", errors="replace")
    tail = buf[-SERIAL_BUFFER_HEAD_TAIL:].decode("utf-8", errors="replace")
    elided = len(buf) - 2 * SERIAL_BUFFER_HEAD_TAIL
    return f"{head}...<{elided} bytes elided>...{tail}"


def _serialize_details(details: Optional[dict]) -> Optional[str]:
    if details is None:
        return None
    redacted = _redact(details)
    text = json.dumps(redacted, default=str, separators=(",", ":"))
    if len(text.encode("utf-8")) > DETAILS_MAX_BYTES:
        trimmed = text.encode("utf-8")[: DETAILS_MAX_BYTES - 32]
        text = trimmed.decode("utf-8", errors="replace") + '..."_truncated":true}'
    return text


def _now_ms() -> str:
    """The current time as stored (UTC, #63), to the millisecond."""
    return timeutil.to_db_ms(timeutil.now())


def row_to_event_dict(row) -> dict[str, Any]:
    """Convert an audit_log row to the public event representation."""
    return {
        "id": row["id"],
        "logged_at": timeutil.db_iso(row["logged_at"]),
        "actor": row["actor"] or "internal",
        "source": row["source"] or "internal",
        "action": row["action"],
        "entity_type": row["entity_type"],
        "entity_id": row["entity_id"],
        "entity_name": row["entity_name"],
        "result": row["result"] or "ok",
        "details": row["details"],
        "claim_id": row["claim_id"],
        "agent": row["agent"] if "agent" in row.keys() else None,
    }


def query_events(
    db: "Database",
    *,
    limit: int = 50,
    sbc: Optional[str] = None,
    actor: Optional[str] = None,
    source: Optional[str] = None,
    result: Optional[str] = None,
    since: Optional[str] = None,
    after_id: Optional[int] = None,
    order_desc: bool = True,
    agent: Optional[str] = None,
) -> list[dict[str, Any]]:
    """Query audit_log rows with the standard activity filters."""
    where: list[str] = []
    params: list[Any] = []
    for value, column in (
        (sbc, "entity_name"),
        (actor, "actor"),
        (source, "source"),
        (result, "result"),
        (agent, "agent"),
    ):
        if value:
            where.append(f"{column} = ?")
            params.append(value)
    if since:
        # An ISO timestamp (with an offset, or UTC without one) compared
        # with the stored UTC text.
        parsed = timeutil.from_db(since)
        if parsed is None:
            raise ValueError(f"since: not a timestamp: {since!r}")
        where.append("logged_at >= ?")
        params.append(timeutil.to_db_ms(parsed))
    if after_id is not None:
        where.append("id > ?")
        params.append(int(after_id))

    sql = "SELECT * FROM audit_log"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY id DESC" if order_desc else " ORDER BY id ASC"
    sql += " LIMIT ?"
    params.append(int(limit))
    return [row_to_event_dict(r) for r in db.execute(sql, tuple(params))]


def prune_old_events(
    db: "Database", *, older_than_days: int = ACTIVITY_RETENTION_DAYS
) -> int:
    """Delete audit events older than the given retention window."""
    cutoff = timeutil.to_db_ms(timeutil.now() - timedelta(days=int(older_than_days)))
    return db.execute_modify(
        """
        DELETE FROM audit_log
        WHERE logged_at < ?
        """,
        (cutoff,),
    )


def emit(
    db: "Database",
    *,
    action: str,
    entity_type: str = "",
    entity_id: Optional[int] = None,
    entity_name: Optional[str] = None,
    result: str = "ok",
    details: Optional[dict] = None,
    actor: Optional[str] = None,
    source: Optional[str] = None,
    agent: Optional[str] = None,
) -> None:
    """Record a single activity event.

    Args:
        db: Database handle.
        action: Canonical verb_noun action name (e.g. "power_on").
        entity_type: Kind of entity acted on (e.g. "sbc", "serial_port").
        entity_id: Numeric ID of the entity (optional).
        entity_name: Human-readable target (e.g. SBC name). Used as `target`.
        result: "ok" | "error" | "forbidden" | "interrupted".
        details: Structured details. Redacted and JSON-encoded.
        actor: Override the contextvar actor (rare; usually leave None).
        source: Override the contextvar source.
        agent: Override the contextvar agent name.

    Never raises — audit failures are logged but do not propagate.
    """
    try:
        effective_actor = actor if actor is not None else _actor.get()
        effective_source = source if source is not None else _source.get()
        effective_agent = agent if agent is not None else _agent.get()
        details_text = _serialize_details(details)
        db.execute_insert(
            """
            INSERT INTO audit_log (
                action, entity_type, entity_id, entity_name,
                details, logged_at, actor, source, result, agent
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                action,
                entity_type,
                entity_id,
                entity_name,
                details_text,
                _now_ms(),
                effective_actor,
                effective_source,
                result,
                effective_agent,
            ),
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("audit.emit failed for action=%s: %s", action, e)


def record_on_sharers(
    db: Optional["Database"],
    boards: Iterable[Any],
    action: str,
    result: str,
    *,
    via: Optional[str],
    via_id: Optional[int] = None,
    details: Optional[dict] = None,
    **reserved: Any,
) -> None:
    """Record ``action`` (with ``result``) on each of ``boards``, the
    boards sharing hardware another board's action touched (#57). Every
    kind of shared hardware is recorded this way when it is touched: plug
    outlets, SDWires, serial devices and relay channels. Call it only once
    the hardware was touched: a refusal before that affected nobody else.

    Each row has ``details`` (a dict) plus ``via`` (the board it was done
    on, or what it was done through), ``via_id`` (that board's id, when
    it is one) and the ``reserved`` keys (such as ``for`` or
    ``channel_id``); those win over a detail of the same name, so a
    caller's details can't collide with them. The row says who was
    affected when it happened, whatever the configuration is later:
    device custody counts it on its own board, and drops it while the
    board ``via_id`` names (by name, without one) still shares the
    hardware, when the original row already counts there.

    Never raises: the hardware has already acted, and a failure to
    record must not change the action's outcome."""
    try:
        merged = {**(details or {}), "via": via, "via_id": via_id, **reserved}
        for board in boards:
            try:
                Target(db, board)._emit(action, result, merged)
            except Exception:  # noqa: BLE001 - never fail a done action
                logger.debug("recording %s on %r failed", action, board, exc_info=True)
    except Exception:  # noqa: BLE001
        logger.debug("recording %s on sharers failed", action, exc_info=True)


class Target:
    """The board a hardware action is recorded against.

    The shared code every front end goes through (power, SDWire, serial,
    boot tests) takes one and records each action once, whichever front
    end called it; the actor, source and agent come from the context.
    Built from a database and an SBC (anything with ``id`` and ``name``).
    """

    def __init__(
        self,
        db: Optional["Database"],
        sbc: Any,
        entity_type: str = "sbc",
        *,
        sharers=None,
        **defaults: Any,
    ):
        self.db = db
        self.sbc = sbc  # as given, with the hardware it had then
        self.sharers = sharers  # the boards sharing its hardware (run_shared)
        self.sbc_id = getattr(sbc, "id", None)
        self.sbc_name = getattr(sbc, "name", None)
        self.entity_type = entity_type
        self.defaults = defaults  # details every event carries (e.g. port)

    def _is_own(self, board: Any) -> bool:
        """Whether ``board`` is this target's: by id where both have one (a
        board may have taken this one's name since, #97). Never for a
        target that isn't a board: a port's alias may be a board's name
        (#99)."""
        if self.entity_type != "sbc":
            return False
        board_id = getattr(board, "id", None)
        if None not in (self.sbc_id, board_id):
            return board_id == self.sbc_id
        return board.name == self.sbc_name

    def record(self, action: str, result: str = "ok", **details: Any) -> None:
        """Record ``action`` on the board (``details`` with None values
        dropped). Without a database (some tests) nothing is recorded."""
        self._emit(action, result, details)

    def _emit(self, action: str, result: str, details: dict) -> None:
        if self.db is None:
            return
        emit(
            self.db,
            action=action,
            entity_type=self.entity_type,
            entity_id=self.sbc_id,
            entity_name=self.sbc_name,
            result=result,
            details={
                k: v for k, v in {**self.defaults, **details}.items() if v is not None
            }
            or None,
        )

    def run(
        self,
        action: str,
        fn: Callable[[], Any],
        *,
        summary: Optional[Callable[[Any], Optional[dict]]] = None,
        failed: Optional[Callable[[Any], bool]] = None,
        **details: Any,
    ) -> Any:
        """Call ``fn()`` and record ``action``, then return what it
        returned. The result is ``error`` (with the message) if it raises,
        which is re-raised, returns False, or ``failed(value)`` is true;
        ``interrupted`` if it is interrupted (Ctrl+C, SystemExit) part way,
        when the hardware may already have changed; ``ok`` otherwise, with
        ``summary(value)`` (a dict) added to the details. A summary that
        fails is left out: the action itself succeeded."""
        return self._run(action, fn, summary, failed, details, self._emit)

    def run_shared(
        self,
        action: str,
        fn: Callable[[Callable[[], None]], Any],
        sharers: Optional[Callable[[], Iterable[Any]]] = None,
        *,
        sharer_action: Optional[str] = None,
        summary: Optional[Callable[[Any], Optional[dict]]] = None,
        failed: Optional[Callable[[Any], bool]] = None,
        late_details: Optional[Callable[[], dict]] = None,
        **details: Any,
    ) -> Any:
        """:meth:`run` for hardware other boards may share. ``fn(touching)``
        calls ``touching()`` just before it first touches the hardware.
        From then on the boards ``sharers()`` returns (default: the
        target's ``sharers``; anything with ``id`` and ``name``; this board
        is left out) were affected too, and are recorded with the same
        result, this call's details and the error, if any (not the
        summary), and ``for: action`` with ``sharer_action``
        (:func:`record_on_sharers`). A refusal before that records
        nothing on them. Recording on them never changes the outcome:
        the value is returned, or the exception raised, as without it.

        ``late_details()`` gives details known only once ``fn`` has run
        (a power-on's wait, #141): called when the event is recorded,
        whatever the outcome, and added to every row, sharers' included."""
        touched: list = []

        def boards() -> list:
            try:
                found = (sharers or self.sharers or list)()
                return [b for b in found if not self._is_own(b)]
            except Exception:  # noqa: BLE001 - recording must not break the action
                logger.debug("sharers of %s unknown", self.sbc_name, exc_info=True)
                return []

        def emit_shared(act: str, result: str, more: dict) -> None:
            try:
                self._emit(act, result, more)
            except Exception:  # noqa: BLE001 - never fail a done action
                logger.debug("recording %s failed", act, exc_info=True)
            if not touched or self.db is None:
                return
            try:
                echo = {**_late(late_details), **details}
                if "error" in more and result != "ok":
                    echo["error"] = more["error"]
                record_on_sharers(
                    self.db,
                    boards(),
                    sharer_action or act,
                    result,
                    via=self.sbc_name,
                    via_id=self.sbc_id if self.entity_type == "sbc" else None,
                    details=echo,
                    **({"for": act} if sharer_action else {}),
                )
            except Exception:  # noqa: BLE001 - never fail a done action
                logger.debug("echo of %s failed", act, exc_info=True)

        return self._run(
            action,
            lambda: fn(lambda: touched.append(True)),
            summary,
            failed,
            details,
            emit_shared,
            late_details,
        )

    @staticmethod
    def _run(
        action: str,
        fn: Callable[[], Any],
        summary: Optional[Callable[[Any], Optional[dict]]],
        failed: Optional[Callable[[Any], bool]],
        details: dict,
        emit_fn: Callable[[str, str, dict], None],
        late_details: Optional[Callable[[], dict]] = None,
    ) -> Any:
        try:
            value = fn()
        except Exception as e:
            emit_fn(
                action,
                "error",
                {
                    **_late(late_details),
                    **details,
                    "error": str(e) or type(e).__name__,
                },
            )
            raise
        except BaseException as e:
            emit_fn(
                action,
                "interrupted",
                {**_late(late_details), **details, "error": type(e).__name__},
            )
            raise
        extra: dict = {}
        if summary is not None and value is not False:
            try:
                extra = dict(summary(value) or {})
            except Exception:  # noqa: BLE001 - never fail a done action
                logger.debug("audit summary for %s failed", action, exc_info=True)
        bad = value is False
        if not bad and failed is not None:
            try:
                bad = bool(failed(value))
            except Exception:  # noqa: BLE001
                logger.debug("audit outcome for %s failed", action, exc_info=True)
        emit_fn(
            action,
            "error" if bad else "ok",
            {**extra, **_late(late_details), **details},
        )
        return value


def _late(late_details: Optional[Callable[[], dict]]) -> dict:
    """``late_details()``, or {} when there is none or it fails: recording
    never fails the action."""
    if late_details is None:
        return {}
    try:
        return dict(late_details() or {})
    except Exception:  # noqa: BLE001 - never fail a done action
        logger.debug("late audit details failed", exc_info=True)
        return {}
