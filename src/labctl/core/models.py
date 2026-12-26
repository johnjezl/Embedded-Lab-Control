"""
Data models for lab controller.

Defines dataclasses for SBCs, serial ports, network addresses, and power plugs.
"""

import json
import sqlite3
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum
from typing import Any, Optional

from labctl.core import timeutil


class Status(Enum):
    """SBC status values."""

    UNKNOWN = "unknown"
    ONLINE = "online"
    OFFLINE = "offline"
    BOOTING = "booting"
    ERROR = "error"


class PortType(Enum):
    """Serial port type values."""

    CONSOLE = "console"
    JTAG = "jtag"
    DEBUG = "debug"


class AddressType(Enum):
    """Network address type values."""

    ETHERNET = "ethernet"
    WIFI = "wifi"


class PlugType(Enum):
    """Power plug type values."""

    TASMOTA = "tasmota"
    KASA = "kasa"
    SHELLY = "shelly"


class ReleaseReason(str, Enum):
    """Reasons a claim transitioned to released state."""

    RELEASED = "released"
    EXPIRED = "expired"
    FORCE_RELEASED = "force-released"
    SESSION_LOST = "session-lost"


class ClaimError(Exception):
    """Base class for claim-related errors."""


class UnknownSBCError(ClaimError):
    """Referenced SBC does not exist."""


class ClaimConflict(ClaimError):
    """Another session holds an active claim on the target SBC."""

    def __init__(self, claim: "Claim"):
        self.claim = claim
        holder = claim.agent_name or "unknown agent"
        super().__init__(
            f"SBC is claimed by '{holder}' until "
            f"{timeutil.iso(claim.expires_at) or 'unknown'}"
        )


class ClaimNotFoundError(ClaimError):
    """No active claim exists on the target SBC."""


class NotClaimantError(ClaimError):
    """The calling session does not hold the active claim."""


class ClaimRequiredError(ClaimError):
    """``claims.require_claim`` is on and the caller holds no claim.

    ``lapsed`` is the caller's own claim on the board that ended without
    being released by them (expired, force-released, its session lost),
    when that is the board's latest claim: the message names it, so a
    claim that ran out mid-task reads as such (#73)."""

    def __init__(self, sbc_name: str, lapsed: Optional["Claim"] = None):
        self.sbc_name = sbc_name
        self.lapsed = lapsed
        message = f"SBC '{sbc_name}' must be claimed first (claims.require_claim is on)"
        if lapsed is not None:
            message += f"; {lapsed.lapse_text()}"
        super().__init__(message)


class NotOperatorError(ClaimError):
    """Only operators may override or force-release another user's claim.

    ``claim`` is the claim the override would have acted on (None for an
    unclaimed board under ``claims.require_claim``)."""

    def __init__(self, message: str = "", claim=None):
        super().__init__(message)
        self.claim = claim


@dataclass(frozen=True)
class NonfunctionalRelease:
    """A board's last release statement, when it said ``functional: no``
    (#84 §7, Phase 2): the claim that ended with it (``release_reason``
    ``released``, the board's highest such claim id; the claim Phase 1's
    ``last_fingerprint`` comes from).

    It is what a board with ``custody_ack_required`` on makes the next
    claimant acknowledge (:class:`NonfunctionalUnacknowledgedError`), and
    what the web detail page shows. ``functional_state`` is the holder's
    free text (None when it gave none)."""

    claim_id: int
    agent_name: str
    custody_id: Optional[str]
    released_at: Optional[datetime]
    functional_state: Optional[str]

    def to_dict(self) -> dict:
        """The ``last_release`` object of a refusal, the same on every
        surface."""
        return {
            "claim_id": self.claim_id,
            "agent_name": self.agent_name,
            "custody_id": self.custody_id,
            "released_at": timeutil.iso(self.released_at),
            "functional_state": self.functional_state,
        }

    def text(self) -> str:
        """Who released it, when, and what it said, for messages."""
        state = self.functional_state or "no functional_state given"
        return (
            f"by '{self.agent_name}' at "
            f"{timeutil.iso(self.released_at) or 'an unknown time'}: {state}"
        )


@dataclass(frozen=True)
class CustodyStatus:
    """A board's custody badges on the web dashboard (#84 §3, §7; #87),
    from :meth:`ResourceManager.custody_status`.

    - ``warning``: the custody warning about the board's most recent
      ended claim (:func:`labctl.core.custody.warning_text`, as a block
      with no caller identity says it), or None.
    - ``not_functional``: the board's last release statement said
      ``functional: no`` (Phase 2's definition, whatever
      ``custody_ack_required`` is; a later ``yes`` or ``unknown`` clears
      it).
    - ``no_statement``: the board's most recent ended claim ended without
      a statement (expired, force-released, session lost). Both can hold.
    - ``ack_required``: the board's ``custody_ack_required``.
    - ``ack_pending``: a claim must acknowledge the last release
      statement now (``ack_required`` and that statement said
      ``functional: no``: the claim gate's condition).
    """

    warning: Optional[str] = None
    not_functional: bool = False
    no_statement: bool = False
    ack_required: bool = False
    ack_pending: bool = False


class NonfunctionalUnacknowledgedError(ClaimError):
    """A claim refused because the board requires an acknowledgement
    (``custody_ack_required``) and its last release statement said
    ``functional: no`` (#84 §7). Nothing was claimed, and nothing the
    claim's transaction swept was kept (the next sweep does it).

    ``release`` is that statement's claim. The message names the flag of
    the surface that raised it: :meth:`message_for`."""

    def __init__(self, sbc_name: str, release: NonfunctionalRelease):
        self.sbc_name = sbc_name
        self.release = release
        super().__init__(self.message_for("acknowledge_nonfunctional=true"))

    def message_for(self, flag: str) -> str:
        """The refusal's message, telling the caller to retry with
        ``flag`` (each surface names its own)."""
        return (
            f"SBC '{self.sbc_name}' was last released as not functional "
            f"{self.release.text()}. This board requires an acknowledgement "
            f"to claim it after that: claim again with {flag}"
        )


@dataclass(frozen=True)
class ClaimActor:
    """Who is acting on a board, for claim checks (D013).

    ``owner`` is the authenticated labctl username, if any: a claim made
    by that user from any session (MCP, REST, an earlier server process)
    counts as theirs. ``operator`` may override another user's claim; it
    defaults to False so a caller that forgets to set it fails closed.
    """

    session_id: str
    owner: Optional[str] = None
    operator: bool = False

    def holds(self, claim: "Claim") -> bool:
        """Whether ``claim`` is this actor's: the same session, or the same
        authenticated user (an empty owner matches nothing)."""
        return not self.keys().isdisjoint(self.claim_keys(claim))

    def keys(self) -> frozenset[tuple[str, str]]:
        """The identities this actor holds a claim by: its session and,
        when authenticated, its user. It holds a claim that shares one
        (:meth:`claim_keys`)."""
        keys = {("session", self.session_id)}
        if self.owner:
            keys.add(("owner", self.owner))
        return frozenset(keys)

    @staticmethod
    def claim_keys(claim: "Claim") -> frozenset[tuple[str, str]]:
        """The identities that hold ``claim``, as :meth:`keys` gives them.
        Custody indexes claims by them (labctl.core.custody.unattributed)."""
        keys = {("session", claim.session_id)}
        if claim.owner:
            keys.add(("owner", claim.owner))
        return frozenset(keys)

    @classmethod
    def for_activity(cls, actor: Optional[str]) -> "ClaimActor":
        """The ClaimActor for an activity-log ``actor``.

        It is the ClaimActor that the front end which recorded ``actor``
        uses for its claim checks. Custody ties an action to a claim with
        ``for_activity(actor).holds(claim)``, the same rule. (The activity
        log has no claim column; see labctl.core.audit.)

        - MCP (``mcp-stdio:...``, ``mcp-http:<pid>-<epoch>[:<user>]``): the
          actor is the session ID. Over authenticated HTTP its third field
          is the user, the owner (mcp_server._caller_actor).
        - REST and web UI (``api:<u>``, ``web:<u>``): session ``web:<u>``,
          owner ``u``. ``anonymous`` (auth off) has no owner. This is how
          web.claims.web_actor builds it.
        - CLI (``cli:<u>``): session :func:`cli_session_id` of ``u`` on
          this host, as the CLI builds it. The actor doesn't carry the
          host; the CLI runs where the database is.
        - Anything else (``internal``, a daemon): a session of that name,
          which holds no claim.
        """
        actor = actor or ""
        kind, _, rest = actor.partition(":")
        if kind == SessionKind.MCP_HTTP.value:
            user = actor.split(":", 2)[2] if actor.count(":") >= 2 else ""
            return cls(session_id=actor, owner=user or None)
        if kind in ("api", "web") and rest:
            return cls(
                session_id=f"web:{rest}",
                owner=None if rest == "anonymous" else rest,
            )
        if kind == "cli" and rest:
            return cls(session_id=cli_session_id(rest))
        return cls(session_id=actor)


def cli_session_id(user: str, host: Optional[str] = None) -> str:
    """The claim session ID of CLI user ``user`` on ``host`` (default:
    this machine): ``cli-<user>@<host>``.

    It is scoped to user and host, so a release by the claimant works
    across invocations (labctl.cli._cli_session_id).
    """
    if host is None:
        import socket

        host = socket.gethostname()
    return f"cli-{user}@{host}"


class ClaimHold(str, Enum):
    """How a claim is kept (#73).

    ``fixed``: it lasts ``duration_seconds`` from its last activity (a
    renewal, or a call on the board by its holder). ``session``: it lasts
    while the MCP session that made it does; the session heartbeats it,
    and ``duration_seconds`` is the heartbeat window
    (``claims.session_timeout_minutes``) after which a silent session's
    claim expires.
    """

    FIXED = "fixed"
    SESSION = "session"


class SessionKind(str, Enum):
    """Transport/origin of a claim session."""

    MCP_STDIO = "mcp-stdio"
    MCP_HTTP = "mcp-http"
    CLI = "cli"
    WEB = "web"


# ---------------------------------------------------------------------------
# Device custody (#84, #85; schema v16)
# ---------------------------------------------------------------------------

#: Longest custody_id accepted, in characters after stripping.
CUSTODY_ID_MAX_CHARS = 128


class InvalidCustodyIdError(ValueError):
    """A ``custody_id`` a caller supplied that is not a string, too long,
    or holds a refused character (raised before anything is claimed), or a
    lookup key that is not a string or is blank. An id labctl derives never
    raises it (:func:`normalize_custody_key`)."""


# Letters that render as blank space (Hangul fillers). Their Unicode
# category is Lo, so the category check below doesn't catch them.
_BLANK_LETTERS = frozenset("\u115f\u1160\u3164\uffa0")


def _custody_char_refused(ch: str) -> bool:
    """Whether ``ch`` may not appear in a custody id.

    Refused: control, format and other non-printing characters (category
    ``C*``); line and paragraph separators (``Zl``, ``Zp``); spaces other
    than U+0020 (``Zs``, such as a no-break space); and blank letters.
    A custody id is shown to other agents and to people. An invisible or
    look-alike character would make two different ids look the same.
    """
    category = unicodedata.category(ch)
    if category[0] == "C" or category in ("Zl", "Zp"):
        return True
    if category == "Zs" and ch != " ":
        return True
    return ch in _BLANK_LETTERS


def validate_custody_id(value: Any) -> Optional[str]:
    """Check a ``custody_id`` a caller supplies (#84 §1).

    Args:
        value: What the caller passed.

    Returns:
        The id with surrounding whitespace removed, or None when ``value``
        is None or blank (the caller then gets the default identity).

    Raises:
        InvalidCustodyIdError: not a string, longer than
            :data:`CUSTODY_ID_MAX_CHARS` characters, or containing a
            refused character (see :func:`_custody_char_refused`).
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise InvalidCustodyIdError(
            f"custody_id must be a string, not {type(value).__name__}"
        )
    text = value.strip()
    for ch in text:
        if _custody_char_refused(ch):
            raise InvalidCustodyIdError(
                "custody_id contains an invisible, control or separator "
                f"character (U+{ord(ch):04X})"
            )
    if len(text) > CUSTODY_ID_MAX_CHARS:
        raise InvalidCustodyIdError(
            f"custody_id is {len(text)} characters; the limit is "
            f"{CUSTODY_ID_MAX_CHARS}"
        )
    return text or None


def normalize_custody_key(value: Any) -> str:
    """A custody identity labctl derived, in the one form it is stored and
    looked up in. It never raises: a derived identity must never refuse a
    claim.

    - A value that isn't a string becomes its ``str()``.
    - Surrounding whitespace is stripped.
    - Each refused character (see :func:`_custody_char_refused`) is
      replaced by ``<U+XXXX>``, its code point in hex (at least four
      digits, upper case). So ``api:b\u00a0ob`` is stored as
      ``api:b<U+00A0>ob``.

    The result has no refused characters and no surrounding whitespace,
    so normalizing it again changes nothing: a stored id looked up through
    this function finds itself. A caller-supplied id that passed
    :func:`validate_custody_id` is unchanged by it too. There is no length
    limit: a derived id holds a session ID or a username of any length.
    """
    text = value if isinstance(value, str) else str(value)
    return "".join(
        f"<U+{ord(ch):04X}>" if _custody_char_refused(ch) else ch for ch in text.strip()
    )


def custody_key(value: Any) -> str:
    """The key get_custody looks a custody id up by: the id normalized as
    a derived one is (:func:`normalize_custody_key`), so a stored derived
    id is found whatever characters its source held.

    Raises:
        InvalidCustodyIdError: not a string, or blank.
    """
    if not isinstance(value, str):
        raise InvalidCustodyIdError(
            f"custody_id must be a string, not {type(value).__name__}"
        )
    key = normalize_custody_key(value)
    if not key:
        raise InvalidCustodyIdError("custody_id is required")
    return key


def derived_custody_id(session_id: str, session_kind: str, owner: Optional[str]) -> str:
    """The custody identity the default rule (#84 §1) gives a claim, worked
    out from the claim alone, normalized (:func:`normalize_custody_key`).

    - An MCP claim: its session ID.
    - A CLI claim (session ``cli-<user>@<host>``, actor ``cli:<user>``):
      ``cli:<user>``.
    - A ``web`` claim: ``api:<owner>``, or ``api:anonymous`` without auth.
      Only the REST API makes these (actor ``api:<user>``); the web UI has
      no claim form.

    Schema v16 backfills existing claims with it, so a CLI or REST user's
    first claim after the upgrade continues their history.
    :meth:`ResourceManager.claim_sbc` falls back to it when no front end
    set the actor. (Over MCP HTTP the session ID is per server process and
    user, D015; the MCP surface passes a per-connection default.)
    """
    derived = session_id
    if session_kind == SessionKind.CLI.value and session_id.startswith("cli-"):
        user, at, _host = session_id[len("cli-") :].rpartition("@")
        if at and user:
            derived = f"cli:{user}"
    elif session_kind == SessionKind.WEB.value:
        derived = f"api:{owner or 'anonymous'}"
    return normalize_custody_key(derived)


#: Release statement limits (#84 §2), in UTF-8 bytes (1 KiB = 1024).
SUMMARY_MAX_BYTES = 2048
FUNCTIONAL_STATE_MAX_BYTES = 1024
FINGERPRINT_MAX_KEYS = 32
FINGERPRINT_MAX_BYTES = 2048


class Functional(str, Enum):
    """What a releasing holder says about the board it leaves (#84 §2):
    ``no`` means it knows it left the board broken."""

    YES = "yes"
    NO = "no"
    UNKNOWN = "unknown"


class ChangeCategory(str, Enum):
    """What kind of change a holder declares with ``record_change`` (#84
    §4). A fixed set; the custody_changes table's CHECK lists the same
    values (labctl.core.database.CUSTODY_CHANGES_DDL)."""

    SOFTWARE = "software"  # packages, services, files on the board's OS
    BOOT = "boot"  # boot entries, boot order, bootloader config
    STORAGE = "storage"  # images written, partitions, filesystems
    FIRMWARE = "firmware"
    CONFIG = "config"  # network or other settings
    HARDWARE = "hardware"  # cables, attached peripherals
    OTHER = "other"


class InvalidReleaseStatementError(ValueError):
    """A release statement over a limit or of the wrong type. ``field``
    names the offending field. Nothing is released: the caller fixes the
    statement and releases again."""

    def __init__(self, field: str, message: str) -> None:
        super().__init__(message)
        self.field = field


def _utf8_len(text: str, name: str, error: type, *, label: Optional[str] = None) -> int:
    """``text``'s size in UTF-8 bytes. Text that has no UTF-8 form (a lone
    surrogate such as "\\ud800", which JSON and surrogateescaped argv
    can carry) raises ``error(name, ...)``: it could be neither measured
    nor stored, so it is refused, naming the field, instead of
    crashing. ``label`` (default ``name``) is what the message calls
    ``text``, e.g. one key of a fingerprint."""
    try:
        return len(text.encode("utf-8"))
    except UnicodeEncodeError as exc:
        bad = text[exc.start : exc.end]
        raise error(
            name,
            f"{label or name} is not valid text: it has {bad!r} at character "
            f"{exc.start}, which has no UTF-8 form (a lone surrogate); "
            "remove it",
        ) from None


def _checked_text(
    name: str, value: Any, limit: int, error: type, *, required: bool = False
) -> Optional[str]:
    """A release statement's or declared change's text field, checked:
    stripped, at most ``limit`` UTF-8 bytes, else ``error(name, ...)``.
    None, or blank once stripped, is None, unless ``required``, which
    refuses both."""
    if value is None:
        if required:
            raise error(name, f"{name} is required")
        return None
    if not isinstance(value, str):
        raise error(name, f"{name} must be a string, not {type(value).__name__}")
    text = value.strip()
    if not text:
        if required:
            raise error(name, f"{name} must not be blank")
        return None
    size = _utf8_len(text, name, error)
    if size > limit:
        raise error(name, f"{name} is {size} bytes (UTF-8); the limit is {limit} bytes")
    return text


class InvalidClaimTextError(ValueError):
    """A claim's free text (reason, agent name) that has no UTF-8
    form, so it can't be stored (#115). ``field`` names the offending
    field and ``code`` is the error code the surfaces return. Nothing is
    claimed, requested or released."""

    code = "invalid_claim_text"

    def __init__(self, field: str, message: str) -> None:
        super().__init__(message)
        self.field = field


def check_claim_text(**fields: Optional[str]) -> None:
    """Refuse claim text with a lone surrogate, as release statements and
    declared changes do (:func:`_utf8_len`). Each keyword is a field and
    its text; None is skipped. ``custody_id`` has its own, stricter check
    (:func:`validate_custody_id`), and ``context`` needs none: it is
    stored as ASCII-escaped JSON.

    Raises:
        InvalidClaimTextError: naming the first such field.
    """
    for name, value in fields.items():
        if value is not None:
            _utf8_len(value, name, InvalidClaimTextError)


def _statement_text(name: str, value: Any, limit: int) -> Optional[str]:
    return _checked_text(name, value, limit, InvalidReleaseStatementError)


def fingerprint_json(fingerprint: dict) -> str:
    """A fingerprint as stored and as its size is measured: compact JSON,
    non-ASCII kept as UTF-8."""
    return json.dumps(fingerprint, separators=(",", ":"), ensure_ascii=False)


@dataclass(frozen=True)
class ReleaseStatement:
    """What a holder says about a board when it releases it (#84 §2).

    Constructing one validates and normalizes it (an instance is always
    within the limits): text is stripped and blank text is None;
    ``functional`` is ``yes``/``no``/``unknown`` in any case, with
    surrounding whitespace ignored, None meaning ``unknown``; an empty
    fingerprint is None. Raises :class:`InvalidReleaseStatementError`.

    Attributes:
        summary: What was done (at most 2048 UTF-8 bytes).
        functional_state: What the board does at power-on now (at most
            1024 bytes).
        functional: A :class:`Functional` value.
        fingerprint: String pairs the next holder can compare with the
            board: at most 32 keys, keys non-empty and without leading or
            trailing whitespace (``" a"`` and ``"a"`` would read as one
            key but compare as two), values strings (numbers,
            booleans and None are refused, not converted), at most 2048
            bytes as compact JSON.
    """

    summary: Optional[str] = None
    functional_state: Optional[str] = None
    functional: Optional[str] = Functional.UNKNOWN.value
    fingerprint: Optional[dict] = None

    def __post_init__(self) -> None:
        set_ = object.__setattr__  # frozen: normalize in place once
        set_(
            self, "summary", _statement_text("summary", self.summary, SUMMARY_MAX_BYTES)
        )
        set_(
            self,
            "functional_state",
            _statement_text(
                "functional_state", self.functional_state, FUNCTIONAL_STATE_MAX_BYTES
            ),
        )
        set_(self, "functional", self._check_functional(self.functional))
        set_(self, "fingerprint", self._check_fingerprint(self.fingerprint))

    @staticmethod
    def _check_functional(value: Any) -> str:
        if value is None:
            return Functional.UNKNOWN.value
        if isinstance(value, str):
            try:
                return Functional(value.strip().lower()).value
            except ValueError:
                pass
        raise InvalidReleaseStatementError(
            "functional",
            f"functional must be one of yes, no, unknown; got {value!r}",
        )

    @staticmethod
    def _check_fingerprint(value: Any) -> Optional[dict]:
        if value is None:
            return None
        if not isinstance(value, dict):
            raise InvalidReleaseStatementError(
                "fingerprint",
                "fingerprint must be an object of string keys to string "
                f"values, not {type(value).__name__}",
            )
        if not value:
            return None
        if len(value) > FINGERPRINT_MAX_KEYS:
            raise InvalidReleaseStatementError(
                "fingerprint",
                f"fingerprint has {len(value)} keys; the limit is "
                f"{FINGERPRINT_MAX_KEYS}",
            )
        for key, item in value.items():
            if not isinstance(key, str) or not key.strip():
                raise InvalidReleaseStatementError(
                    "fingerprint",
                    f"fingerprint keys must be non-empty strings: {key!r}",
                )
            if key != key.strip():
                raise InvalidReleaseStatementError(
                    "fingerprint",
                    f"fingerprint key {key!r} has leading or trailing "
                    "whitespace; remove it",
                )
            if not isinstance(item, str):
                raise InvalidReleaseStatementError(
                    "fingerprint",
                    f"fingerprint value of {key!r} must be a string, not "
                    f"{type(item).__name__}",
                )
            # A lone surrogate is reported where it is, not at its
            # position in the compact JSON measured below.
            for text, label in (
                (key, f"fingerprint key {key!r}"),
                (item, f"fingerprint value of {key!r}"),
            ):
                _utf8_len(
                    text, "fingerprint", InvalidReleaseStatementError, label=label
                )
        copy = dict(value)  # later changes to the caller's dict don't count
        size = _utf8_len(
            fingerprint_json(copy), "fingerprint", InvalidReleaseStatementError
        )
        if size > FINGERPRINT_MAX_BYTES:
            raise InvalidReleaseStatementError(
                "fingerprint",
                f"fingerprint is {size} bytes as compact JSON; the limit is "
                f"{FINGERPRINT_MAX_BYTES} bytes",
            )
        return copy


#: Change declaration limits (#84 §4, #86): texts in UTF-8 bytes, as the
#: release statement's are, and how many changes one claim may declare.
CHANGE_DESCRIPTION_MAX_BYTES = 1024
CHANGE_REVERT_HINT_MAX_BYTES = 1024
CHANGES_MAX_PER_CLAIM = 100


class InvalidChangeError(ValueError):
    """A declared change with a field missing, blank, over a limit or of
    the wrong type.
    ``field`` names the offending field and ``code`` is the error code the
    surfaces return. Nothing is recorded: the caller fixes the change and
    declares it again."""

    code = "invalid_change"

    def __init__(self, field: str, message: str) -> None:
        super().__init__(message)
        self.field = field


#: How much of a refused value an error message quotes (characters of its
#: repr): a megabyte of category must not come back as a megabyte error.
_ECHO_MAX_CHARS = 64


def _echo(value: Any) -> str:
    """``repr(value)``, cut to _ECHO_MAX_CHARS with a "…"."""
    text = repr(value)
    if len(text) > _ECHO_MAX_CHARS:
        text = text[: _ECHO_MAX_CHARS - 1] + "…"
    return text


class InvalidCategoryError(InvalidChangeError):
    """A declared change's category is missing or not one of
    ChangeCategory's values. ``valid_categories`` lists them, for the
    caller to pick from. The message quotes a bad value cut short
    (:func:`_echo`)."""

    code = "invalid_category"

    def __init__(self, value: Any) -> None:
        self.valid_categories = [c.value for c in ChangeCategory]
        valid = ", ".join(self.valid_categories)
        if value is None:
            message = f"category is required: one of {valid}"
        else:
            message = f"category must be one of {valid}; got {_echo(value)}"
        super().__init__("category", message)


class TooManyChangesError(ClaimError):
    """The claim already has CHANGES_MAX_PER_CLAIM declared changes. A
    claim's changes are shown to every later holder, so they are capped:
    summarize the rest in the release statement. Each surface names its
    own way to give that summary (:meth:`text`)."""

    code = "too_many_changes"

    def __init__(self, sbc_name: str, limit: int = CHANGES_MAX_PER_CLAIM) -> None:
        self.sbc_name = sbc_name
        self.limit = limit
        super().__init__(self.text("the release statement's summary"))

    def text(self, summary: str) -> str:
        """The message, naming ``summary``: where the caller gives the
        release statement's summary on its surface."""
        return (
            f"Your claim on '{self.sbc_name}' already has {self.limit} "
            f"declared changes, the most a claim may have; describe the rest "
            f"in {summary}"
        )


def _change_text(name: str, value: Any, limit: int, *, required: bool) -> Optional[str]:
    return _checked_text(name, value, limit, InvalidChangeError, required=required)


@dataclass(frozen=True)
class ChangeDeclaration:
    """A change a holder declares on the board it holds (#84 §4).

    Constructing one validates and normalizes it, as a ReleaseStatement
    is (an instance is always within the limits), and raises
    :class:`InvalidChangeError` (:class:`InvalidCategoryError` for the
    category):

    - ``category``: exactly one of :class:`ChangeCategory`'s values (no
      case folding: the set is fixed and short, and the error lists it);
    - ``description``: required, a string, stripped, not blank, at most
      CHANGE_DESCRIPTION_MAX_BYTES as UTF-8;
    - ``revert_hint``: optional, a string, stripped (blank is None), at
      most CHANGE_REVERT_HINT_MAX_BYTES.

    The fields are checked in that order, so the first bad one is named.
    """

    category: str
    description: str
    revert_hint: Optional[str] = None

    def __post_init__(self) -> None:
        set_ = object.__setattr__  # frozen: normalize in place once
        category = self.category
        if not isinstance(category, str) or category not in {
            c.value for c in ChangeCategory
        }:
            raise InvalidCategoryError(category)
        set_(
            self,
            "description",
            _change_text(
                "description",
                self.description,
                CHANGE_DESCRIPTION_MAX_BYTES,
                required=True,
            ),
        )
        set_(
            self,
            "revert_hint",
            _change_text(
                "revert_hint",
                self.revert_hint,
                CHANGE_REVERT_HINT_MAX_BYTES,
                required=False,
            ),
        )


@dataclass
class CustodyChange:
    """A change declared under a claim (``custody_changes``, schema v18).

    It lives as long as its claim: pruning the claim deletes it (ON
    DELETE CASCADE). ``actor`` is the activity-log actor that declared it.
    """

    id: Optional[int] = None
    claim_id: int = 0
    category: str = ChangeCategory.OTHER.value
    description: str = ""
    revert_hint: Optional[str] = None
    actor: Optional[str] = None
    recorded_at: Optional[datetime] = None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "CustodyChange":
        return cls(
            id=row["id"],
            claim_id=row["claim_id"],
            category=row["category"],
            description=row["description"],
            revert_hint=row["revert_hint"],
            actor=row["actor"],
            recorded_at=_parse_timestamp(row["recorded_at"]),
        )

    def to_dict(self) -> dict:
        """The stored change, as record_change returns it."""
        return {
            "id": self.id,
            "claim_id": self.claim_id,
            "category": self.category,
            "description": self.description,
            "revert_hint": self.revert_hint,
            "actor": self.actor,
            "recorded_at": timeutil.iso(self.recorded_at),
        }

    def custody_dict(self) -> dict:
        """The change as a full custody block lists it under its holder."""
        return {
            "category": self.category,
            "description": self.description,
            "revert_hint": self.revert_hint,
            "recorded_at": timeutil.iso(self.recorded_at),
        }


@dataclass
class SerialDevice:
    """Physical USB-serial adapter registered in the system."""

    id: Optional[int] = None
    name: str = ""
    usb_path: str = ""
    vendor: Optional[str] = None
    model: Optional[str] = None
    serial_number: Optional[str] = None
    created_at: Optional[datetime] = None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "SerialDevice":
        """Create SerialDevice from database row."""
        return cls(
            id=row["id"],
            name=row["name"],
            usb_path=row["usb_path"],
            vendor=row["vendor"],
            model=row["model"],
            serial_number=row["serial_number"],
            created_at=row["created_at"],
        )


@dataclass
class SerialPort:
    """Serial port assignment linking a serial device to an SBC."""

    id: Optional[int] = None
    sbc_id: int = 0
    port_type: PortType = PortType.CONSOLE
    device_path: str = ""
    tcp_port: Optional[int] = None
    baud_rate: int = 115200
    alias: Optional[str] = None
    serial_device_id: Optional[int] = None
    created_at: Optional[datetime] = None

    # Populated by manager when loading relations
    serial_device: Optional[SerialDevice] = None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "SerialPort":
        """Create SerialPort from database row."""
        keys = row.keys()
        return cls(
            id=row["id"],
            sbc_id=row["sbc_id"],
            port_type=PortType(row["port_type"]),
            device_path=row["device_path"],
            tcp_port=row["tcp_port"],
            baud_rate=row["baud_rate"],
            alias=row["alias"] if "alias" in keys else None,
            serial_device_id=(
                row["serial_device_id"] if "serial_device_id" in keys else None
            ),
            created_at=row["created_at"],
        )


@dataclass
class NetworkAddress:
    """Network address for an SBC."""

    id: Optional[int] = None
    sbc_id: int = 0
    address_type: AddressType = AddressType.ETHERNET
    ip_address: str = ""
    mac_address: Optional[str] = None
    hostname: Optional[str] = None
    created_at: Optional[datetime] = None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "NetworkAddress":
        """Create NetworkAddress from database row."""
        return cls(
            id=row["id"],
            sbc_id=row["sbc_id"],
            address_type=AddressType(row["address_type"]),
            ip_address=row["ip_address"],
            mac_address=row["mac_address"],
            hostname=row["hostname"],
            created_at=row["created_at"],
        )


@dataclass
class PowerPlug:
    """Power plug assignment for an SBC."""

    id: Optional[int] = None
    sbc_id: int = 0
    plug_type: PlugType = PlugType.TASMOTA
    address: str = ""
    plug_index: int = 1
    created_at: Optional[datetime] = None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "PowerPlug":
        """Create PowerPlug from database row."""
        return cls(
            id=row["id"],
            sbc_id=row["sbc_id"],
            plug_type=PlugType(row["plug_type"]),
            address=row["address"],
            plug_index=row["plug_index"],
            created_at=row["created_at"],
        )


@dataclass
class SDWireDevice:
    """SD card multiplexer (SDWire/SDWireC/SDWire3) device."""

    id: Optional[int] = None
    name: str = ""
    serial_number: str = ""
    device_type: str = "sdwirec"  # sdwire, sdwirec, sdwire3
    created_at: Optional[datetime] = None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "SDWireDevice":
        """Create SDWireDevice from database row."""
        return cls(
            id=row["id"],
            name=row["name"],
            serial_number=row["serial_number"],
            device_type=row["device_type"],
            created_at=row["created_at"],
        )


@dataclass
class SBC:
    """Single Board Computer record."""

    id: Optional[int] = None
    name: str = ""
    project: Optional[str] = None
    description: Optional[str] = None
    ssh_user: str = "root"
    status: Status = Status.UNKNOWN
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None

    # Cached power observation written by the monitor daemon every cycle.
    # Read by `labctl status --fast` to avoid live network probes.
    last_power_state: Optional[str] = None  # "on" | "off" | "unknown"
    last_power_at: Optional[str] = None

    # Per-SBC power-cycle off→on delay. None means "use the global default".
    power_cycle_delay_seconds: Optional[float] = None

    # Custody (#84 §7, schema v18): claims after a ``functional: no``
    # release statement need an acknowledgement. Off by default.
    custody_ack_required: bool = False

    # USB recovery (#72, schema v20): the sysfs port path the board's
    # recovery cable is in ("1-5"), and the VID:PID it has there (None:
    # labctl.recovery.DEFAULT_VID_PID). None: not configured.
    recovery_usb_path: Optional[str] = None
    recovery_usb_vid_pid: Optional[str] = None

    # Related objects (populated by manager)
    serial_ports: list[SerialPort] = field(default_factory=list)
    network_addresses: list[NetworkAddress] = field(default_factory=list)
    power_plug: Optional[PowerPlug] = None
    sdwire: Optional[SDWireDevice] = None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "SBC":
        """Create SBC from database row."""
        # Pre-v6 rows may not have the cached-power columns; tolerate that.
        try:
            last_power_state = row["last_power_state"]
        except (IndexError, KeyError):
            last_power_state = None
        try:
            last_power_at = row["last_power_at"]
        except (IndexError, KeyError):
            last_power_at = None
        # Pre-v7 rows lack the cycle-delay column.
        try:
            power_cycle_delay_seconds = row["power_cycle_delay_seconds"]
        except (IndexError, KeyError):
            power_cycle_delay_seconds = None
        # Pre-v18 rows lack the acknowledgement setting: off.
        try:
            custody_ack_required = bool(row["custody_ack_required"])
        except (IndexError, KeyError):
            custody_ack_required = False
        # Pre-v20 rows lack the recovery USB port.
        try:
            recovery_usb_path = row["recovery_usb_path"]
            recovery_usb_vid_pid = row["recovery_usb_vid_pid"]
        except (IndexError, KeyError):
            recovery_usb_path = recovery_usb_vid_pid = None
        return cls(
            id=row["id"],
            name=row["name"],
            project=row["project"],
            description=row["description"],
            ssh_user=row["ssh_user"],
            status=Status(row["status"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            last_power_state=last_power_state,
            last_power_at=last_power_at,
            power_cycle_delay_seconds=power_cycle_delay_seconds,
            custody_ack_required=custody_ack_required,
            recovery_usb_path=recovery_usb_path,
            recovery_usb_vid_pid=recovery_usb_vid_pid,
        )

    @property
    def console_port(self) -> Optional[SerialPort]:
        """Get console serial port if assigned."""
        for port in self.serial_ports:
            if port.port_type == PortType.CONSOLE:
                return port
        return None

    @property
    def primary_ip(self) -> Optional[str]:
        """Get primary IP address (ethernet preferred)."""
        for addr in self.network_addresses:
            if addr.address_type == AddressType.ETHERNET:
                return addr.ip_address
        if self.network_addresses:
            return self.network_addresses[0].ip_address
        return None

    def to_dict(self, include_ids: bool = False) -> dict:
        """Convert SBC to JSON-serializable dict.

        Args:
            include_ids: Include database IDs in output (for REST API).
        """
        data = {
            "name": self.name,
            "project": self.project,
            "description": self.description,
            "ssh_user": self.ssh_user,
            "status": self.status.value,
            "primary_ip": self.primary_ip,
            "custody_ack_required": self.custody_ack_required,
            "recovery_usb_path": self.recovery_usb_path,
            "recovery_usb_vid_pid": self.recovery_usb_vid_pid,
        }
        if include_ids:
            data["id"] = self.id

        if self.serial_ports:
            data["serial_ports"] = [
                {
                    **({"id": p.id} if include_ids else {}),
                    "type": p.port_type.value,
                    "device": p.device_path,
                    "alias": p.alias,
                    "tcp_port": p.tcp_port,
                    "baud_rate": p.baud_rate,
                    "serial_device": p.serial_device.name if p.serial_device else None,
                }
                for p in self.serial_ports
            ]

        if self.network_addresses:
            data["network_addresses"] = [
                {
                    **({"id": a.id} if include_ids else {}),
                    "type": a.address_type.value,
                    "ip": a.ip_address,
                    "mac": a.mac_address,
                    "hostname": a.hostname,
                }
                for a in self.network_addresses
            ]

        if self.power_plug:
            data["power_plug"] = {
                **({"id": self.power_plug.id} if include_ids else {}),
                "type": self.power_plug.plug_type.value,
                "address": self.power_plug.address,
                "index": self.power_plug.plug_index,
            }

        if self.sdwire:
            data["sdwire"] = {
                "name": self.sdwire.name,
                "serial_number": self.sdwire.serial_number,
                "device_type": self.sdwire.device_type,
            }

        return data


def _parse_timestamp(value) -> Optional[datetime]:
    """Parse a stored timestamp into an aware UTC datetime (#63)."""
    return timeutil.from_db(value)


def json_object(text: Optional[str]) -> Optional[dict]:
    """A stored JSON object, or None (NULL, unparseable, not an object)."""
    if not text:
        return None
    try:
        value = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return None
    return value if isinstance(value, dict) else None


@dataclass
class ClaimRequest:
    """A polite release request recorded against an active claim."""

    id: Optional[int] = None
    claim_id: int = 0
    requested_by: str = ""
    reason: str = ""
    requested_at: Optional[datetime] = None
    acknowledged: bool = False

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "ClaimRequest":
        return cls(
            id=row["id"],
            claim_id=row["claim_id"],
            requested_by=row["requested_by"],
            reason=row["reason"],
            requested_at=_parse_timestamp(row["requested_at"]),
            acknowledged=bool(row["acknowledged"]),
        )

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "requested_by": self.requested_by,
            "reason": self.reason,
            "requested_at": (timeutil.iso(self.requested_at)),
            "acknowledged": self.acknowledged,
        }


@dataclass
class Claim:
    """Exclusive-access claim on an SBC.

    Expiry is computed as ``last_activity + duration_seconds``; the
    ``expires_at`` column is a materialized view of that rule, rewritten
    alongside ``last_activity`` on every heartbeat.
    """

    id: Optional[int] = None
    sbc_id: int = 0
    agent_name: str = ""
    session_id: str = ""
    session_kind: str = ""
    # Authenticated labctl username (MCP HTTP, REST, web login), else None.
    owner: Optional[str] = None
    # ClaimHold value: "fixed" or "session" (kept alive by its MCP session).
    hold: str = ClaimHold.FIXED.value
    reason: str = ""
    context: Optional[dict] = None
    acquired_at: Optional[datetime] = None
    duration_seconds: int = 0
    last_activity: Optional[datetime] = None
    expires_at: Optional[datetime] = None
    renewal_count: int = 0
    released_at: Optional[datetime] = None
    release_reason: Optional[ReleaseReason] = None
    released_by: Optional[str] = None
    pending_requests: list[ClaimRequest] = field(default_factory=list)
    # Custody (schema v16, #84): who the holder says it is, for custody
    # only (never read by ClaimActor or any claim check), and what it said
    # and labctl knew when it released the claim (release_reason
    # 'released' only; NULL for claims that ended any other way).
    custody_id: Optional[str] = None
    release_summary: Optional[str] = None
    release_functional_state: Optional[str] = None
    release_functional: Optional[str] = None
    release_fingerprint: Optional[dict] = None
    release_observed: Optional[dict] = None

    # Populated by manager when loading relations
    sbc_name: Optional[str] = None

    # Set only on the Claim ResourceManager.claim_sbc returns, when the
    # claim acknowledged the board's last release as not functional
    # (#84 §7): that release's claim id. Not stored (the activity log
    # records the acknowledgement) and not in to_dict.
    acknowledged_release: Optional[int] = field(default=None, compare=False)

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "Claim":
        keys = row.keys()
        context = None
        if row["context_json"]:
            try:
                context = json.loads(row["context_json"])
            except (json.JSONDecodeError, TypeError):
                context = None
        release_reason = None
        if row["release_reason"]:
            try:
                release_reason = ReleaseReason(row["release_reason"])
            except ValueError:
                release_reason = None
        return cls(
            id=row["id"],
            sbc_id=row["sbc_id"],
            agent_name=row["agent_name"],
            session_id=row["session_id"],
            session_kind=row["session_kind"],
            owner=row["owner"] if "owner" in keys else None,
            hold=(row["hold"] if "hold" in keys else None) or ClaimHold.FIXED.value,
            reason=row["reason"],
            context=context,
            acquired_at=_parse_timestamp(row["acquired_at"]),
            duration_seconds=row["duration_seconds"],
            last_activity=_parse_timestamp(row["last_activity"]),
            expires_at=_parse_timestamp(row["expires_at"]),
            renewal_count=row["renewal_count"],
            released_at=_parse_timestamp(row["released_at"]),
            release_reason=release_reason,
            released_by=row["released_by"],
            sbc_name=row["sbc_name"] if "sbc_name" in keys else None,
            custody_id=row["custody_id"] if "custody_id" in keys else None,
            release_summary=(
                row["release_summary"] if "release_summary" in keys else None
            ),
            release_functional_state=(
                row["release_functional_state"]
                if "release_functional_state" in keys
                else None
            ),
            release_functional=(
                row["release_functional"] if "release_functional" in keys else None
            ),
            release_fingerprint=json_object(
                row["release_fingerprint"] if "release_fingerprint" in keys else None
            ),
            release_observed=json_object(
                row["release_observed"] if "release_observed" in keys else None
            ),
        )

    @property
    def has_statement(self) -> bool:
        """Whether its holder released it, which is what carries a release
        statement (#84 §2): a plain release by a client that passed none is
        a statement with functional ``unknown`` and no text. Claims that
        expired, lost their session or were force-released have none."""
        return self.release_reason == ReleaseReason.RELEASED

    def statement_dict(self, include_fingerprint: bool = True) -> Optional[dict]:
        """The release statement as shown (None without one)."""
        if not self.has_statement:
            return None
        data = {
            "summary": self.release_summary,
            "functional_state": self.release_functional_state,
            # A row released before v16 recorded none: unknown.
            "functional": self.release_functional or Functional.UNKNOWN.value,
        }
        if include_fingerprint:
            data["fingerprint"] = self.release_fingerprint
        return data

    @property
    def is_active(self) -> bool:
        """True if the claim is unreleased and within its deadline."""
        if self.released_at is not None:
            return False
        if self.expires_at is not None and timeutil.now() > self.expires_at:
            return False
        return True

    @property
    def time_remaining(self) -> Optional[timedelta]:
        if not self.is_active or self.expires_at is None:
            return None
        return self.expires_at - timeutil.now()

    @property
    def session_held(self) -> bool:
        return self.hold == ClaimHold.SESSION.value

    @property
    def lapsed(self) -> bool:
        """Ended without its holder releasing it: past its deadline
        (swept or not), force-released, or its session lost."""
        if self.released_at is None:
            return not self.is_active
        return self.release_reason in (
            ReleaseReason.EXPIRED,
            ReleaseReason.FORCE_RELEASED,
            ReleaseReason.SESSION_LOST,
        )

    @property
    def lapsed_at(self) -> Optional[datetime]:
        """When a lapsed claim ended: an expired one at its deadline,
        swept or not (as :meth:`lapse_text` says, and custody reports),
        otherwise at its release."""
        if self.released_at is None or self.release_reason == ReleaseReason.EXPIRED:
            return self.expires_at
        return self.released_at

    def _idle_timeout_text(self) -> str:
        """Which timeout ended an expired claim, so that its holder doesn't
        take the lapse for a fault of the board (#134)."""
        seconds = self.duration_seconds
        length = f"{seconds // 60} min" if seconds >= 60 else f"{seconds} s"
        if self.session_held:
            return (
                f"claim idle timeout: {length} without a sign of life from "
                "its session"
            )
        return f"claim idle timeout: {length} without a call on the board"

    def lapse_text(self) -> str:
        """How this (lapsed) claim ended, addressed to its holder: "your
        claim on 'x' (claimed by 'a' at T) expired at T2"."""
        board = f" on '{self.sbc_name}'" if self.sbc_name else ""
        text = (
            f"your claim{board} (claimed by '{self.agent_name}' at "
            f"{timeutil.iso(self.acquired_at)})"
        )
        if self.released_at is None or self.release_reason == ReleaseReason.EXPIRED:
            return (
                f"{text} expired at {timeutil.iso(self.expires_at)} "
                f"({self._idle_timeout_text()})"
            )
        when = timeutil.iso(self.released_at)
        if self.release_reason == ReleaseReason.FORCE_RELEASED:
            return f"{text} was force-released by '{self.released_by}' at {when}"
        return f"{text} was released at {when} because its session ended"

    def to_dict(self, include_ids: bool = False) -> dict:
        data = {
            "agent_name": self.agent_name,
            "session_kind": self.session_kind,
            "reason": self.reason,
            "acquired_at": (timeutil.iso(self.acquired_at)),
            "expires_at": (timeutil.iso(self.expires_at)),
            "last_activity": (timeutil.iso(self.last_activity)),
            "duration_seconds": self.duration_seconds,
            "renewal_count": self.renewal_count,
            "is_active": self.is_active,
        }
        if self.owner:
            data["owner"] = self.owner
        data["hold"] = self.hold
        data["custody_id"] = self.custody_id
        remaining = self.time_remaining
        if remaining is not None:
            data["time_remaining_seconds"] = max(0, int(remaining.total_seconds()))
        if self.context:
            data["context"] = self.context
        if self.sbc_name:
            data["sbc_name"] = self.sbc_name
        if self.released_at is not None:
            data["released_at"] = timeutil.iso(self.released_at)
            data["release_reason"] = (
                self.release_reason.value if self.release_reason else None
            )
            data["released_by"] = self.released_by
        if self.has_statement:
            data["statement"] = self.statement_dict()
            data["observed"] = self.release_observed
        if self.pending_requests:
            data["pending_requests"] = [r.to_dict() for r in self.pending_requests]
        if include_ids:
            data["id"] = self.id
            data["sbc_id"] = self.sbc_id
        return data


# ---------------------------------------------------------------------------
# Actuators / bindings (schema v8)
# ---------------------------------------------------------------------------


class ActuatorKind(str, Enum):
    """Top-level category of an actuator."""

    RELAY = "relay"
    GPIO = "gpio"


class DriverName(str, Enum):
    """Concrete driver implementations.

    v1 ships ``LCUS1_SERIAL``; the others are placeholders for future
    driver work referenced by the spec but not yet implemented.
    """

    LCUS1_SERIAL = "lcus1_serial"
    NUMATO_ACM = "numato_acm"
    HID_GENERIC = "hid_generic"
    SYSFS_GPIO = "sysfs_gpio"


class ChannelState(str, Enum):
    """Physical state of a relay contact."""

    OPEN = "open"
    CLOSED = "closed"


class ShapeMode(str, Enum):
    """Whether a binding represents sustained or pulsed actuation."""

    LATCH = "latch"
    MOMENTARY = "momentary"


class SamplePhase(str, Enum):
    """When the binding's value is consequential relative to power."""

    PRE_POWER = "pre_power"
    POST_POWER = "post_power"  # stored by older versions; never acted on
    NONE = "none"


# post_power was accepted before anything acted on it. New bindings can't
# use it; ones already stored are shown as inactive.
POST_POWER_REFUSED = (
    "post-power bindings aren't implemented yet: nothing would set the "
    "relay after power-on. Use phase none (or pre-power for a strap that "
    "must be set before power-on)"
)
POST_POWER_INACTIVE = "inactive: post_power isn't acted on yet"


class DesiredState(str, Enum):
    """Operator intent for a binding (persistent across daemon restarts)."""

    ASSERTED = "asserted"
    RELEASED = "released"
    FOLLOWING_POWER = "following_power"


# Recommended purposes — the binding `purpose` column stores any string,
# but provisioning UIs should default to / suggest these.
KNOWN_PURPOSES = (
    "recovery_mode",
    "boot_select",
    "power_button",
    "reset_button",
    "usb_data_break",
    "usb_power_break",
    "dut_input",
)


@dataclass
class Actuator:
    """A USB-controlled relay (or similar single-bit actuator)."""

    id: Optional[int] = None
    name: str = ""
    kind: ActuatorKind = ActuatorKind.RELAY
    driver: DriverName = DriverName.LCUS1_SERIAL
    device_path: Optional[str] = None
    vid: Optional[str] = None
    pid: Optional[str] = None
    serial_no: Optional[str] = None
    last_probe_at: Optional[datetime] = None
    last_probe_result: Optional[str] = None
    created_at: Optional[datetime] = None

    # Populated by the manager when relations are loaded.
    channels: list["ActuatorChannel"] = field(default_factory=list)

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "Actuator":
        return cls(
            id=row["id"],
            name=row["name"],
            kind=ActuatorKind(row["kind"]),
            driver=DriverName(row["driver"]),
            device_path=row["device_path"],
            vid=row["vid"],
            pid=row["pid"],
            serial_no=row["serial_no"],
            last_probe_at=_parse_timestamp(row["last_probe_at"]),
            last_probe_result=row["last_probe_result"],
            created_at=row["created_at"],
        )

    def to_dict(self, include_ids: bool = False) -> dict:
        data: dict = {
            "name": self.name,
            "kind": self.kind.value,
            "driver": self.driver.value,
            "device_path": self.device_path,
            "vid": self.vid,
            "pid": self.pid,
            "serial_no": self.serial_no,
            "last_probe_at": (timeutil.iso(self.last_probe_at)),
            "last_probe_result": self.last_probe_result,
        }
        if include_ids:
            data["id"] = self.id
        if self.channels:
            data["channels"] = [
                c.to_dict(include_ids=include_ids) for c in self.channels
            ]
        return data


@dataclass
class ActuatorChannel:
    """One outlet / channel on an actuator."""

    id: Optional[int] = None
    actuator_id: int = 0
    channel_index: int = 1  # 1-based
    label: Optional[str] = None
    default_state: ChannelState = ChannelState.OPEN
    last_state: Optional[ChannelState] = None
    last_changed_at: Optional[datetime] = None
    cycle_count: int = 0
    created_at: Optional[datetime] = None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "ActuatorChannel":
        last_raw = row["last_state"]
        return cls(
            id=row["id"],
            actuator_id=row["actuator_id"],
            channel_index=row["channel_index"],
            label=row["label"],
            default_state=ChannelState(row["default_state"]),
            last_state=ChannelState(last_raw) if last_raw else None,
            last_changed_at=_parse_timestamp(row["last_changed_at"]),
            cycle_count=row["cycle_count"],
            created_at=row["created_at"],
        )

    def to_dict(self, include_ids: bool = False) -> dict:
        data: dict = {
            "channel_index": self.channel_index,
            "label": self.label,
            "default_state": self.default_state.value,
            "last_state": self.last_state.value if self.last_state else None,
            "last_changed_at": (timeutil.iso(self.last_changed_at)),
            "cycle_count": self.cycle_count,
        }
        if include_ids:
            data["id"] = self.id
            data["actuator_id"] = self.actuator_id
        return data


@dataclass
class Binding:
    """A (target SBC, purpose) → actuator-channel association."""

    id: Optional[int] = None
    sbc_id: int = 0
    purpose: str = ""
    actuator_channel_id: int = 0
    shape_mode: ShapeMode = ShapeMode.LATCH
    shape_active: ChannelState = ChannelState.CLOSED
    momentary_pulse_ms: Optional[int] = None
    sample_phase: SamplePhase = SamplePhase.NONE
    desired_state: DesiredState = DesiredState.RELEASED
    notes: Optional[str] = None
    created_at: Optional[datetime] = None

    # Populated by manager when joining for display.
    sbc_name: Optional[str] = None
    actuator_name: Optional[str] = None
    channel_index: Optional[int] = None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "Binding":
        keys = row.keys()
        return cls(
            id=row["id"],
            sbc_id=row["sbc_id"],
            purpose=row["purpose"],
            actuator_channel_id=row["actuator_channel_id"],
            shape_mode=ShapeMode(row["shape_mode"]),
            shape_active=ChannelState(row["shape_active"]),
            momentary_pulse_ms=row["momentary_pulse_ms"],
            sample_phase=SamplePhase(row["sample_phase"]),
            desired_state=DesiredState(row["desired_state"]),
            notes=row["notes"],
            created_at=row["created_at"],
            sbc_name=row["sbc_name"] if "sbc_name" in keys else None,
            actuator_name=(row["actuator_name"] if "actuator_name" in keys else None),
            channel_index=(row["channel_index"] if "channel_index" in keys else None),
        )

    def to_dict(self, include_ids: bool = False) -> dict:
        data: dict = {
            "purpose": self.purpose,
            "shape": {
                "mode": self.shape_mode.value,
                "active": self.shape_active.value,
                "momentary_pulse_ms": self.momentary_pulse_ms,
                "sample_phase": self.sample_phase.value,
            },
            "desired_state": self.desired_state.value,
            "notes": self.notes,
        }
        if self.sample_phase is SamplePhase.POST_POWER:
            data["shape"]["sample_phase_note"] = POST_POWER_INACTIVE
        if self.sbc_name:
            data["sbc_name"] = self.sbc_name
        if self.actuator_name:
            data["actuator_name"] = self.actuator_name
        if self.channel_index is not None:
            data["channel_index"] = self.channel_index
        if include_ids:
            data["id"] = self.id
            data["sbc_id"] = self.sbc_id
            data["actuator_channel_id"] = self.actuator_channel_id
        return data
