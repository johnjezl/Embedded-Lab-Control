"""Device custody, phase 1 (#85, spec #84): custody identity, release
statements, the observed state at release, and the custody block that
ResourceManager.get_custody builds from claims and the activity log."""

import ast
import json
import socket
import sqlite3
import threading
import time
from datetime import timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from labctl.actuators.runtime import _ECHOED_VERBS
from labctl.core import audit, timeutil
from labctl.core.custody import (
    CUSTODY_ACTIONS,
    CUSTODY_COMPACT_MAX_BYTES,
    CUSTODY_COMPACT_MAX_HOLDERS,
    CUSTODY_CONFIG_ACTIONS,
    CUSTODY_IGNORED_ACTIONS,
    CUSTODY_UNCHANGED_MAX_CHARS,
    HARDWARE_USED,
    Row,
    compact_block,
    custody_identity,
    floor_ms,
    select_claims,
    truncate,
    unattributed,
    unchanged_block,
)
from labctl.core.database import get_database
from labctl.core.manager import ResourceManager
from labctl.core.models import (
    CHANGES_MAX_PER_CLAIM,
    ChannelState,
    Claim,
    ClaimActor,
    ClaimConflict,
    ClaimNotFoundError,
    CustodyChange,
    DriverName,
    InvalidCustodyIdError,
    InvalidReleaseStatementError,
    NotClaimantError,
    PlugType,
    PortType,
    ReleaseReason,
    ReleaseStatement,
    ShapeMode,
    UnknownSBCError,
    cli_session_id,
    normalize_custody_key,
    validate_custody_id,
)

SRC = Path(__file__).resolve().parents[2] / "src" / "labctl"

MCP_A = "mcp-stdio:100-1"
MCP_B = "mcp-stdio:200-2"
HTTP = "mcp-http:4242-1700000000:alice"
NOTE = "ended without a statement ({}); state unknown"


@pytest.fixture(autouse=True)
def reset_audit_context():
    audit.set_context("internal", "internal")
    yield
    audit.set_context("internal", "internal")


@pytest.fixture
def manager(tmp_path, clock):
    m = ResourceManager(get_database(tmp_path / "lab.db"))
    m.create_sbc(name="pi-1")
    m.create_sbc(name="pi-2")
    return m


def _claim(
    m,
    sbc="pi-1",
    session=MCP_A,
    kind="mcp-stdio",
    owner=None,
    custody=None,
    agent=None,
    seconds=3600,
    reason="testing",
    default=None,
):
    """Claim as a direct caller would; ``default`` is the surface's
    default_custody_id (left out when None)."""
    extra = {} if default is None else {"default_custody_id": default}
    return m.claim_sbc(
        sbc_name=sbc,
        agent_name=agent or session,
        session_id=session,
        session_kind=kind,
        duration_seconds=seconds,
        reason=reason,
        owner=owner,
        custody_id=custody,
        **extra,
    )


def _release(m, sbc="pi-1", session=MCP_A, owner=None, **statement):
    return m.release_claim(
        sbc,
        session,
        owner=owner,
        statement=ReleaseStatement(**statement) if statement else None,
    )


def _act(m, sbc, actor, action="power_cycle", result="ok", **details):
    """Record ``action`` on ``sbc`` as ``actor``, the way the shared
    hardware code does (audit.Target) under a front end's context."""
    board = m.get_sbc_by_name(sbc)
    source = actor.split(":", 1)[0]
    with audit.activity_context(actor, source):
        audit.Target(m.db, board).record(action, result, **details)


def _cycle(m, sbc, actor):
    """A real power cycle through the runtime (shared-outlet echoes too)."""
    from labctl.actuators.runtime import power_cycle_with_bindings

    controller = MagicMock()
    controller.power_on.return_value = True
    controller.power_off.return_value = True
    with audit.activity_context(actor, actor.split(":", 1)[0]):
        power_cycle_with_bindings(
            m, m.get_sbc_by_name(sbc), controller, 5, sleep_fn=lambda s: None
        )


def _custody(m, custody=MCP_A, sbc="pi-1", **kw):
    return m.get_custody(sbc, custody, **kw)


def _size(block):
    return len(json.dumps(block, separators=(",", ":")).encode("utf-8"))


# ---------------------------------------------------------------------------
# Custody identity
# ---------------------------------------------------------------------------


class TestCustodyIdentityRule:
    """labctl.core.custody.custody_identity: the identity every surface
    reports custody for, and the note about an unapplied custody_id."""

    HELD = Claim(session_id="s", session_kind="mcp-stdio", custody_id="Y")
    OWN_NOTE = (
        "custody_id 'X' was not applied: your claim keeps its custody_id "
        "'Y'. Release it and claim again to change it."
    )
    OTHER_NOTE = (
        "custody_id 'X' was not applied: the held claim (another session of "
        "yours) keeps custody_id 'Y'; this report is for 'X'."
    )

    @pytest.mark.parametrize(
        "held, own, given, expected",
        [
            # No open claim: the given id, else the fallback.
            (None, False, None, ("F", None)),
            (None, False, "X", ("X", None)),
            # Your own claim: its custody_id, whatever you give.
            (HELD, True, None, ("Y", None)),
            (HELD, True, "Y", ("Y", None)),
            (HELD, True, "X", ("Y", OWN_NOTE)),
            # Another session's claim of yours: the given id, else the
            # fallback; the held claim keeps its own.
            (HELD, False, None, ("F", None)),
            (HELD, False, "Y", ("Y", None)),
            (HELD, False, "X", ("X", OTHER_NOTE)),
        ],
    )
    def test_rule(self, held, own, given, expected):
        assert custody_identity(held, own, given, "F") == expected

    def test_own_claim_without_custody_id_uses_the_rest(self):
        """A claim with no custody_id (none is stored before v16 for some
        sessions) can't name you: the given id, else the fallback."""
        held = Claim(session_id="s", session_kind="cli", custody_id=None)
        assert custody_identity(held, True, None, "F") == ("F", None)


class TestClaimCustodyId:
    def test_mcp_default_is_the_session(self, manager):
        claim = _claim(manager)
        assert claim.custody_id == MCP_A
        assert claim.to_dict()["custody_id"] == MCP_A

    def test_mcp_http_default_is_the_session(self, manager):
        claim = _claim(
            manager, session="mcp-http:1-1:alice", kind="mcp-http", owner="alice"
        )
        assert claim.custody_id == "mcp-http:1-1:alice"

    @pytest.mark.parametrize(
        "actor, session, kind, owner",
        [
            ("cli:john", "cli-john@lab", "cli", None),
            ("api:alice", "web:alice", "web", "alice"),
            ("api:anonymous", "web:anonymous", "web", None),
            ("web:bob", "web:bob", "web", "bob"),
        ],
    )
    def test_other_surfaces_default_to_the_actor(
        self, manager, actor, session, kind, owner
    ):
        with audit.activity_context(actor, actor.split(":")[0]):
            claim = _claim(manager, session=session, kind=kind, owner=owner)
        assert claim.custody_id == actor

    @pytest.mark.parametrize(
        "session, kind, owner, expected",
        [
            ("cli-john@lab", "cli", None, "cli:john"),
            ("web:alice", "web", "alice", "api:alice"),
            ("web:anonymous", "web", None, "api:anonymous"),
            ("odd", "cli", None, "odd"),
        ],
    )
    def test_without_a_front_end_it_is_worked_out(
        self, manager, session, kind, owner, expected
    ):
        assert _claim(manager, session=session, kind=kind, owner=owner).custody_id == (
            expected
        )

    def test_explicit_is_stored_stripped(self, manager):
        claim = _claim(manager, custody="  slm-os-475 ")
        assert claim.custody_id == "slm-os-475"
        assert manager.get_active_claim("pi-1").custody_id == "slm-os-475"

    def test_blank_explicit_gets_the_default(self, manager):
        assert _claim(manager, custody="   ").custody_id == MCP_A

    def test_invalid_refused_before_anything_is_claimed(self, manager):
        with pytest.raises(InvalidCustodyIdError):
            _claim(manager, custody="x" * 129)
        with pytest.raises(InvalidCustodyIdError):
            _claim(manager, sbc="no-such-board", custody=7)
        assert manager.get_active_claim("pi-1") is None
        assert (
            manager.db.execute("SELECT * FROM audit_log WHERE action != 'create'") == []
        )

    def test_existing_callers_unchanged(self, manager):
        claim = manager.claim_sbc("pi-1", "bot", MCP_A, "mcp-stdio", 600, "work")
        assert claim.is_active
        released = manager.release_claim("pi-1", MCP_A)
        assert released.release_reason.value == "released"
        assert released.released_by == "bot"
        assert released.release_functional == "unknown"
        assert released.release_summary is None
        assert released.release_fingerprint is None
        data = released.to_dict()
        # Additive only: the keys an old client reads are all still there.
        for key in (
            "agent_name",
            "session_kind",
            "reason",
            "acquired_at",
            "expires_at",
            "released_at",
            "release_reason",
            "released_by",
            "hold",
            "is_active",
        ):
            assert key in data
        assert data["statement"] == {
            "summary": None,
            "functional_state": None,
            "functional": "unknown",
            "fingerprint": None,
        }

    def test_active_claim_to_dict_has_no_statement(self, manager):
        data = _claim(manager).to_dict()
        assert "statement" not in data and "observed" not in data

    def test_custody_id_grants_no_claim_rights(self, manager):
        claim = _claim(manager, custody="shared-task")
        # Someone else asserting the same custody_id is still someone else.
        assert not ClaimActor(MCP_B).holds(claim)
        with pytest.raises(ClaimConflict):
            manager.check_claim("pi-1", ClaimActor(MCP_B))
        with pytest.raises(Exception):
            manager.release_claim("pi-1", MCP_B)
        assert manager.get_active_claim("pi-1") is not None

    def test_a_claim_with_another_custody_id_is_still_yours(self, manager):
        claim = _claim(manager, custody="someone-elses-task")
        assert ClaimActor(MCP_A).holds(claim)
        assert manager.check_claim("pi-1", ClaimActor(MCP_A)).id == claim.id
        http = _claim(
            manager,
            sbc="pi-2",
            session="mcp-http:1-1:alice",
            kind="mcp-http",
            owner="alice",
            custody="bob-task",
        )
        assert ClaimActor("mcp-http:9-9:alice", owner="alice").holds(http)

    def test_oversized_custody_id_creates_no_claim(self, manager, clock):
        with pytest.raises(InvalidCustodyIdError):
            _claim(manager, custody="x" * 129)
        assert manager.get_active_claim("pi-1") is None
        assert manager.db.execute_one("SELECT COUNT(*) FROM claims")[0] == 0

    def test_custody_id_whitespace_variant_same_holder(self, manager, clock):
        _claim(manager, custody="  me  ")
        manager.release_claim("pi-1", MCP_A)
        assert manager.get_custody("pi-1", " me ")["baseline"] is not None
        assert manager.get_custody("pi-1", "me")["baseline"] is not None

    def test_positional_calls_unchanged(self, manager):
        c = manager.claim_sbc("pi-1", "bot", "mcp-stdio:5-5", "mcp-stdio", 600, "w")
        assert c.custody_id == "mcp-stdio:5-5"
        manager.release_claim("pi-1", "mcp-stdio:5-5")
        manager.claim_sbc(
            "pi-1",
            "bot",
            "mcp-stdio:5-5",
            "mcp-stdio",
            600,
            "w",
            None,
            60,
            None,
            "fixed",
        )
        forced = manager.force_release_claim("pi-1", "because")
        assert forced.release_functional is None
        assert "statement" not in forced.to_dict()

    def test_force_release_unchanged(self, manager, clock):
        _claim(manager)
        r = manager.force_release_claim("pi-1", "need")
        assert r.release_reason == ReleaseReason.FORCE_RELEASED
        with pytest.raises(ClaimNotFoundError):
            manager.force_release_claim("pi-1", "need")


class TestOwnerWithUnusualSpace:
    def test_nbsp_owner_custody_id_looks_up_as_stored(self, manager):
        """An owner with a no-break space: the derived custody_id looks up
        the claim it was stored on."""
        owner = "b ob"
        _claim(manager, session="web:x", kind="web", owner=owner)
        _release(manager, session="web:x", owner=owner)
        block = manager.get_custody("pi-1", f"api:{owner}")
        assert block["activity_since_your_release"] is False, block


class TestDerivedCustodyIds:
    """The 128-character limit applies only to a custody_id a caller
    supplies: an id labctl derives (from a session ID or username of any
    length) is stored and can be looked up."""

    def test_long_mcp_http_user_default(self, manager, clock):
        user = "u" * 130
        session = f"mcp-http:1-1:{user}"
        c = _claim(manager, session=session, kind="mcp-http", owner=user)
        assert c.custody_id == session
        _release(manager, session=session, owner=user)
        block = manager.get_custody("pi-1", c.custody_id)
        assert block["activity_since_your_release"] is False

    def test_long_cli_user_default(self, manager, clock):
        user = "j" * 130
        with audit.activity_context(f"cli:{user}", "cli"):
            c = _claim(manager, session=cli_session_id(user), kind="cli")
            manager.release_claim("pi-1", cli_session_id(user))
        assert c.custody_id == f"cli:{user}"
        block = manager.get_custody("pi-1", c.custody_id)
        assert block["activity_since_your_release"] is False

    def test_surface_default_custody_id(self, manager, clock):
        """The MCP surface's per-connection default, however long."""
        session = "mcp-http:1-1:" + "u" * 130
        derived = f"{session}#" + "f" * 40
        c = manager.claim_sbc(
            "pi-1",
            "agent",
            session,
            "mcp-http",
            3600,
            "r",
            owner="u" * 130,
            default_custody_id=f"  {derived} ",
        )
        assert c.custody_id == derived
        manager.release_claim("pi-1", session, owner="u" * 130)
        assert manager.get_custody("pi-1", derived)["baseline"] is not None

    def test_supplied_custody_id_wins_over_the_default(self, manager, clock):
        c = manager.claim_sbc(
            "pi-1",
            "a",
            MCP_A,
            "mcp-stdio",
            60,
            "r",
            custody_id="task-1",
            default_custody_id="derived",
        )
        assert c.custody_id == "task-1"

    def test_default_custody_id_is_keyword_only(self, manager, clock):
        args = ("pi-1", "a", MCP_A, "mcp-stdio", 60, "r", None, 60, None)
        with pytest.raises(TypeError):
            manager.claim_sbc(*args, "fixed", None, "derived")

    def test_blank_default_falls_back(self, manager, clock):
        for value in ("", "   "):
            c = manager.claim_sbc(
                "pi-1", "a", MCP_A, "mcp-stdio", 60, "r", default_custody_id=value
            )
            assert c.custody_id == MCP_A
            manager.release_claim("pi-1", MCP_A)

    @pytest.mark.parametrize(
        "value, stored",
        [
            ("a\x00b", "a<U+0000>b"),
            ("a\u200bb", "a<U+200B>b"),
            (" x\u00a0y\u00a0", "x<U+00A0>y"),
            (7, "7"),
        ],
    )
    def test_odd_default_is_escaped_not_refused(self, manager, clock, value, stored):
        c = manager.claim_sbc(
            "pi-1", "a", MCP_A, "mcp-stdio", 60, "r", default_custody_id=value
        )
        assert c.custody_id == stored
        manager.release_claim("pi-1", MCP_A)
        assert manager.get_custody("pi-1", c.custody_id)["baseline"] is not None

    def test_default_from_an_odd_username_does_not_refuse_the_claim(
        self, manager, clock
    ):
        """A username from config is not validated: the identity derived
        from it never refuses a claim (#84: nothing refuses an action)."""
        c = _claim(
            manager,
            session="web:b\u00a0ob",
            kind="web",
            owner="b\u00a0ob",
            default="api:b\u00a0ob",
        )
        assert c.custody_id == "api:b<U+00A0>ob"

    @pytest.mark.parametrize(
        "user", ["b\u00a0ob", "bob\u00a0", "bob ", "b\u3000ob\u2028"]
    )
    def test_fallback_identity_round_trips(self, manager, clock, user):
        """Internal refused characters are escaped, surrounding whitespace
        stripped: the stored id, looked up as stored, finds its baseline."""
        c = _claim(manager, session=f"web:{user}", kind="web", owner=user)
        clock.advance(1)
        manager.release_claim("pi-1", f"web:{user}", owner=user)
        block = manager.get_custody("pi-1", c.custody_id)
        assert block["baseline"] is not None
        assert block["activity_since_your_release"] is False

    def test_actor_identity_round_trips(self, manager, clock):
        with audit.activity_context("cli:j\u00a0o", "cli"):
            c = _claim(manager, session=cli_session_id("j\u00a0o"), kind="cli")
            manager.release_claim("pi-1", cli_session_id("j\u00a0o"))
        assert c.custody_id == "cli:j<U+00A0>o"
        assert manager.get_custody("pi-1", c.custody_id)["baseline"] is not None

    def test_lookup_by_the_raw_form_finds_the_escaped_id(self, manager, clock):
        _claim(manager, session="web:b\u00a0ob", kind="web", owner="b\u00a0ob")
        manager.release_claim("pi-1", "web:b\u00a0ob", owner="b\u00a0ob")
        assert manager.get_custody("pi-1", "api:b\u00a0ob")["baseline"] is not None

    def test_normalizing_twice_changes_nothing(self):
        for raw in ["task-1", " é x ", "a\x00b\u200b", "\u00a0x\u00a0y", "<U+00A0>"]:
            once = normalize_custody_key(raw)
            assert normalize_custody_key(once) == once
        # An id a caller may supply is unchanged.
        assert normalize_custody_key("task 1") == validate_custody_id(" task 1 ")

    def test_huge_default_custody_id_round_trips(self, manager, clock):
        d = "mcp-http:1-1:" + "u" * 5000 + "#abc"
        c = _claim(manager, default=d)
        assert c.custody_id == d
        _release(manager)
        assert _custody(manager, d)["activity_since_your_release"] is False


# ---------------------------------------------------------------------------
# Release statement
# ---------------------------------------------------------------------------


class TestReleaseWithStatement:
    def test_observed_state_read_in_the_release_transaction(self, manager):
        """The claim check, the observed state and the UPDATE share one
        write transaction (BEGIN IMMEDIATE): nothing recorded between the
        read and the release is missing from the observed state."""
        _claim(manager)
        seen = []
        real = manager.observed_state

        def spy(sbc, since=None):
            conn = manager.db._snapshot.get()
            seen.append(conn is not None and conn.in_transaction)
            # Another connection can't write meanwhile.
            other = sqlite3.connect(manager.db.db_path, timeout=0)
            try:
                with pytest.raises(sqlite3.OperationalError, match="locked"):
                    other.execute("BEGIN IMMEDIATE")
            finally:
                other.close()
            return real(sbc, since=since)

        manager.observed_state = spy
        try:
            _release(manager)
        finally:
            del manager.observed_state
        assert seen == [True]
        assert manager.db._snapshot.get() is None

    def test_failed_observed_state_releases_nothing(self, manager):
        _claim(manager)

        def boom(sbc, since=None):
            raise RuntimeError("boom")

        manager.observed_state = boom
        try:
            with pytest.raises(RuntimeError, match="boom"):
                _release(manager)
        finally:
            del manager.observed_state
        assert manager.get_active_claim("pi-1") is not None
        assert manager.db._snapshot.get() is None

    def test_statement_stored_and_returned(self, manager):
        _claim(manager)
        released = _release(
            manager,
            summary="installed ollama",
            functional_state="boots SD Linux",
            functional="Yes",
            fingerprint={"esp_sha": "abc", "BootOrder": "0001"},
        )
        assert released.release_summary == "installed ollama"
        assert released.release_functional_state == "boots SD Linux"
        assert released.release_functional == "yes"
        assert released.release_fingerprint == {"esp_sha": "abc", "BootOrder": "0001"}
        assert released.to_dict()["statement"] == {
            "summary": "installed ollama",
            "functional_state": "boots SD Linux",
            "functional": "yes",
            "fingerprint": {"esp_sha": "abc", "BootOrder": "0001"},
        }
        row = manager.db.execute_one("SELECT release_fingerprint FROM claims")
        assert json.loads(row[0]) == {"esp_sha": "abc", "BootOrder": "0001"}

    def test_rejected_statement_releases_nothing(self, manager):
        _claim(manager)
        with pytest.raises(InvalidReleaseStatementError):
            _release(manager, functional="broken")
        statement = ReleaseStatement(fingerprint={"k": "v"})
        statement.fingerprint.update({f"x{i}": "v" for i in range(40)})
        with pytest.raises(InvalidReleaseStatementError):
            manager.release_claim("pi-1", MCP_A, statement=statement)
        claim = manager.get_active_claim("pi-1")
        assert claim is not None and claim.released_at is None
        assert not [
            r
            for r in manager.db.execute("SELECT action FROM audit_log")
            if r[0] == "release"
        ]

    def test_ends_without_release_have_no_statement(self, manager, clock):
        _claim(manager, seconds=60)
        clock.advance(200)
        manager.expire_stale_claims(grace_seconds=60)
        _claim(manager, sbc="pi-2")
        manager.force_release_claim("pi-2", "maintenance")
        for claim in manager.list_claim_history("pi-1") + manager.list_claim_history(
            "pi-2"
        ):
            assert claim.release_functional is None
            assert claim.release_observed is None
            assert "statement" not in claim.to_dict()

    def test_oversized_summary_refused(self, manager, clock):
        _claim(manager)
        with pytest.raises(InvalidReleaseStatementError) as e:
            ReleaseStatement(summary="x" * 2049)
        assert e.value.field == "summary"
        assert manager.get_active_claim("pi-1") is not None

    def test_mutated_fingerprint_rechecked_at_release(self, manager, clock):
        _claim(manager)
        st = ReleaseStatement(fingerprint={"a": "b"})
        st.fingerprint.update({str(i): "v" for i in range(40)})
        with pytest.raises(InvalidReleaseStatementError):
            manager.release_claim("pi-1", MCP_A, statement=st)
        assert manager.get_active_claim("pi-1") is not None

    def test_release_with_plain_dict_statement(self, manager, clock):
        _claim(manager)
        with pytest.raises(TypeError, match="ReleaseStatement or None, not dict"):
            manager.release_claim("pi-1", MCP_A, statement={"summary": "x"})
        assert manager.get_active_claim("pi-1") is not None

    def test_fingerprint_roundtrip_multibyte(self, manager, clock):
        _claim(manager)
        fp = {"ключ": "значение😀"}
        _release(manager, fingerprint=fp)
        assert _custody(manager, "x", full=True)["last_fingerprint"] == fp

    def test_claim_past_its_deadline_cant_be_released_with_a_statement(
        self, manager, clock
    ):
        _claim(manager, custody="me", seconds=60)
        clock.advance(120)
        with pytest.raises(ClaimNotFoundError):
            _release(manager, summary="x")


class TestReleasedAtPrecision:
    def test_every_end_is_stored_to_the_microsecond(self, manager, clock):
        clock.now = clock.now.replace(microsecond=123456)
        _claim(manager)
        _release(manager)
        _claim(manager, sbc="pi-2")
        manager.force_release_claim("pi-2", "x")
        _claim(manager, seconds=60)
        clock.advance(200)
        manager.expire_stale_claims(grace_seconds=60)
        _claim(manager, session="mcp-stdio:999999999-1", seconds=60)
        clock.advance(200)
        assert manager.release_dead_sessions(grace_seconds=60) == 1
        for row in manager.db.execute("SELECT released_at FROM claims"):
            assert row[0].endswith(".123456"), row[0]

    def test_action_then_release_in_the_same_second(self, manager, clock):
        """Before v16 the release was stored to the second and compared as
        earlier than an action half a second before it."""
        clock.now = clock.now.replace(microsecond=100000)
        _claim(manager, custody="me")
        clock.advance(0.4)  # .500: an action by someone else, no claim
        _act(manager, "pi-1", "cli:john")
        clock.advance(0.4)  # .900: the release, same second
        _release(manager)
        clock.advance(5)
        block = _custody(manager, "me", full=True)
        # The action was before the release: not activity since it.
        assert block["actions_since"] == []
        assert block["activity_since_your_release"] is False

    def test_release_then_action_in_the_same_second(self, manager, clock):
        clock.now = clock.now.replace(microsecond=100000)
        _claim(manager, custody="me")
        clock.advance(0.4)
        _release(manager)
        clock.advance(0.4)
        _act(manager, "pi-1", "cli:john")
        block = _custody(manager, "me", full=True)
        assert block["actions_since"] == [
            {"actor": "cli:john", "counts": {"power_cycle": 1}}
        ]

    @pytest.mark.parametrize("compact", [True, False])
    def test_unswept_pre_v16_deadline_exactly_now(self, manager, clock, compact):
        """A claim never swept whose deadline was stored to the second
        (before v16), read exactly on that second: it hasn't ended yet
        (claim_end), and the baseline query agrees instead of handing
        get_custody a claim with no end. A microsecond later it has."""
        clock.now = clock.now.replace(microsecond=0)
        claim = _claim(manager, custody="old")
        manager.db.execute_modify(
            "UPDATE claims SET expires_at = ?, released_at = NULL WHERE id = ?",
            (timeutil.to_db_s(clock.now), claim.id),
        )
        deadline = clock.now
        block = _custody(manager, "old", full=not compact)
        assert block["baseline"] is None
        clock.advance(0.000001)
        block = _custody(manager, "old", full=not compact)
        assert block["baseline"] == timeutil.iso(deadline)


# ---------------------------------------------------------------------------
# Observed state at release
# ---------------------------------------------------------------------------


class TestObservedState:
    def _relay(self, m, sbc, purpose="recovery_mode", name="relay-a", path=None):
        a = m.get_actuator_by_name(name) or m.create_actuator(
            name, DriverName.LCUS1_SERIAL, device_path=path or f"/dev/{name}"
        )
        index = len(a.channels) + 1
        ch = m.add_actuator_channel(a.id, index)
        return m.create_binding(
            m.get_sbc_by_name(sbc).id,
            purpose,
            ch.id,
            shape_mode=ShapeMode.LATCH,
            shape_active=ChannelState.CLOSED,
        )

    def test_nothing_on_record(self, manager):
        _claim(manager)
        observed = _release(manager).release_observed
        assert observed == {
            "power": None,
            "relays": [],
            "sdwire": None,
            "image_flashed": None,
        }

    def test_power_from_the_latest_action(self, manager, clock):
        _claim(manager)
        _act(manager, "pi-1", MCP_A, "power_on")
        clock.advance(1)
        _act(manager, "pi-1", MCP_A, "power_off")
        clock.advance(1)
        power = _release(manager).release_observed["power"]
        assert power["state"] == "off" and power["source"] == "action"
        assert power["at"] == timeutil.iso(clock.now - timedelta(seconds=1))[:23] + (
            "000Z"
        )

    def test_failed_power_action_leaves_it_unknown(self, manager, clock):
        _act(manager, "pi-1", MCP_A, "power_on")
        clock.advance(1)
        _act(manager, "pi-1", MCP_A, "power_off", result="error")
        _act(manager, "pi-1", MCP_A, "power_cycle", result="forbidden")
        sbc = manager.get_sbc_by_name("pi-1")
        assert manager.observed_state(sbc)["power"]["state"] == "unknown"

    def test_recovery_leaves_power_on(self, manager):
        _act(manager, "pi-1", MCP_A, "power_off")
        _act(manager, "pi-1", MCP_A, "enter_recovery")
        sbc = manager.get_sbc_by_name("pi-1")
        assert manager.observed_state(sbc)["power"]["state"] == "on"

    def test_monitor_column_when_newer(self, manager, clock):
        sbc = manager.get_sbc_by_name("pi-1")
        clock.advance(-3600)  # the action an hour ago (the monitor is real time)
        _act(manager, "pi-1", MCP_A, "power_off")
        clock.advance(3600)
        manager.update_power_observation(sbc.id, "ON")
        power = manager.observed_state(manager.get_sbc_by_name("pi-1"))["power"]
        assert power["state"] == "on" and power["source"] == "monitor"

    def test_action_when_newer_than_the_monitor(self, manager, clock):
        sbc = manager.get_sbc_by_name("pi-1")
        manager.update_power_observation(sbc.id, "on")
        clock.advance(3600)
        _act(manager, "pi-1", MCP_A, "power_off")
        power = manager.observed_state(manager.get_sbc_by_name("pi-1"))["power"]
        assert (power["state"], power["source"]) == ("off", "action")

    def test_monitor_unknown(self, manager):
        sbc = manager.get_sbc_by_name("pi-1")
        manager.update_power_observation(sbc.id, None)
        power = manager.observed_state(manager.get_sbc_by_name("pi-1"))["power"]
        assert (power["state"], power["source"]) == ("unknown", "monitor")

    def test_shared_outlet_echo_counts_for_power(self, manager):
        for name in ("pi-1", "pi-2"):
            sbc = manager.get_sbc_by_name(name)
            manager.assign_power_plug(sbc.id, PlugType.TASMOTA, "10.0.0.9")
        _cycle(manager, "pi-2", "cli:john")
        power = manager.observed_state(manager.get_sbc_by_name("pi-1"))["power"]
        assert power["state"] == "on"

    def test_relays(self, manager):
        b = self._relay(manager, "pi-1")
        self._relay(manager, "pi-1", purpose="boot_select")
        manager.update_channel_state(b.actuator_channel_id, ChannelState.CLOSED)
        _claim(manager)
        relays = _release(manager).release_observed["relays"]
        assert relays == [
            {
                "purpose": "boot_select",
                "actuator": "relay-a",
                "channel": 2,
                "state": None,
            },
            {
                "purpose": "recovery_mode",
                "actuator": "relay-a",
                "channel": 1,
                "state": "closed",
            },
        ]

    def test_sdwire_position(self, manager, clock):
        sw = manager.create_sdwire_device(name="sw-1", serial_number="sn-1")
        sbc = manager.get_sbc_by_name("pi-1")
        manager.assign_sdwire(sbc.id, sw.id)
        observed = manager.observed_state(manager.get_sbc_by_name("pi-1"))
        assert observed["sdwire"] == {"device": "sw-1", "position": None, "at": None}
        clock.advance(1)
        _act(manager, "pi-1", MCP_A, "sdwire_to_host")
        clock.advance(1)
        _act(manager, "pi-1", MCP_A, "flash_image", image="a.img")
        observed = manager.observed_state(manager.get_sbc_by_name("pi-1"))
        assert observed["sdwire"]["position"] == "host"
        clock.advance(1)
        _act(manager, "pi-1", MCP_A, "sdwire_to_dut")
        clock.advance(1)
        _act(manager, "pi-1", MCP_A, "flash_image", result="error")  # no move
        observed = manager.observed_state(manager.get_sbc_by_name("pi-1"))
        assert observed["sdwire"]["position"] == "dut"
        clock.advance(1)
        _act(manager, "pi-1", MCP_A, "sdwire_to_host", result="error")
        observed = manager.observed_state(manager.get_sbc_by_name("pi-1"))
        assert observed["sdwire"]["position"] is None
        assert observed["sdwire"]["at"] is not None

    def test_sdwire_switched_through_a_sharing_board(self, manager, clock):
        sw = manager.create_sdwire_device(name="sw-1", serial_number="sn-1")
        for name in ("pi-1", "pi-2"):
            manager.assign_sdwire(manager.get_sbc_by_name(name).id, sw.id)
        clock.advance(1)
        _act(manager, "pi-1", MCP_A, "sdwire_to_host")
        clock.advance(1)
        _act(manager, "pi-2", "cli:john", "sdwire_to_dut")
        observed = manager.observed_state(manager.get_sbc_by_name("pi-1"))
        assert observed["sdwire"]["position"] == "dut"

    def test_sdwire_events_before_the_assignment_dont_count(self, manager, clock):
        _act(manager, "pi-1", MCP_A, "sdwire_to_host")  # an earlier device
        clock.advance(1)
        sw = manager.create_sdwire_device(name="sw-2", serial_number="sn-2")
        manager.assign_sdwire(manager.get_sbc_by_name("pi-1").id, sw.id)
        observed = manager.observed_state(manager.get_sbc_by_name("pi-1"))
        assert observed["sdwire"]["position"] is None

    def test_image_flashed_only_within_the_claim(self, manager, clock):
        _act(manager, "pi-1", "cli:john", "flash_image", image="old.img")
        clock.advance(1)
        _claim(manager)
        clock.advance(1)
        assert _release(manager).release_observed["image_flashed"] is None
        clock.advance(1)
        _claim(manager)
        clock.advance(1)
        _act(manager, "pi-1", MCP_A, "flash_image", image="new.img", sha256="f00")
        clock.advance(1)
        _act(manager, "pi-1", MCP_A, "flash_image", result="error", image="bad.img")
        flashed = _release(manager).release_observed["image_flashed"]
        assert flashed["image"] == "new.img"
        assert flashed["sha256"] == "f00"
        assert flashed["at"].endswith("Z")

    def test_image_flashed_without_a_recorded_hash(self, manager, clock):
        _claim(manager)
        clock.advance(1)
        _act(manager, "pi-1", MCP_A, "flash_image", image="a.img", bytes_written=9)
        flashed = _release(manager).release_observed["image_flashed"]
        assert (flashed["image"], flashed["sha256"]) == ("a.img", None)

    def test_flash_through_a_sharing_board_is_this_boards_image(self, manager, clock):
        """A flash through a shared SDWire writes this board's card too."""
        sw = manager.create_sdwire_device(name="sw", serial_number="sn")
        for name in ("pi-1", "pi-2"):
            manager.assign_sdwire(manager.get_sbc_by_name(name).id, sw.id)
        claim = _claim(manager, custody="me")
        clock.advance(5)
        _act(manager, "pi-2", MCP_A, "flash_image", image="x.img")
        clock.advance(5)
        released = _release(manager)
        assert released.release_observed["sdwire"]["position"] == "host"
        flashed = released.release_observed["image_flashed"]
        assert flashed["image"] == "x.img"
        # Before this claim, or before pi-2 was given the SDWire: not counted.
        assert (
            manager.observed_state(
                manager.get_sbc_by_name("pi-1"),
                since=claim.acquired_at + timedelta(seconds=6),
            )["image_flashed"]
            is None
        )


class TestUploadedImageSha256:
    """image_flashed.sha256 comes from the images table (uploads, D014)
    when the flash didn't record one, and only for the very file that was
    uploaded (its file_id)."""

    UPLOADED = "1:2:3:4"

    def _upload(self, manager, name, sha, file_id=UPLOADED):
        manager.db.execute_insert(
            "INSERT INTO images (name, uploaded_by, size, sha256, file_id)"
            " VALUES (?, 'alice', 1, ?, ?)",
            (name, sha, file_id),
        )

    def _flashed(self, manager, image, **details):
        _act(manager, "pi-1", "cli:eve", "flash_image", image=image, **details)
        sbc = manager.get_sbc_by_name("pi-1")
        return manager.observed_state(sbc)["image_flashed"]

    def test_uploaded_image(self, manager, clock):
        self._upload(manager, "os.img", "ab" * 32)
        flashed = self._flashed(manager, "os.img", file_id=self.UPLOADED)
        assert flashed["sha256"] == "ab" * 32

    def test_host_file_of_the_same_name_is_unknown(self, manager, clock):
        """A stdio flash of /home/u/build/os.img: another file than the
        upload named os.img, so its hash is unknown."""
        self._upload(manager, "os.img", "ab" * 32)
        flashed = self._flashed(manager, "os.img", file_id="9:9:9:9")
        assert flashed["image"] == "os.img" and flashed["sha256"] is None

    def test_replaced_after_the_flash(self, manager, clock):
        """The upload on record is a newer file (new identity): the
        flashed file's hash is unknown."""
        self._upload(manager, "os.img", "ab" * 32, file_id="1:5:6:4")
        assert self._flashed(manager, "os.img", file_id=self.UPLOADED)["sha256"] is None

    def test_flash_without_an_identity_is_unknown(self, manager, clock):
        self._upload(manager, "os.img", "ab" * 32)
        assert self._flashed(manager, "os.img")["sha256"] is None

    def test_unknown_image(self, manager, clock):
        self._upload(manager, "os.img", "ab" * 32)
        flashed = self._flashed(manager, "other.img", file_id=self.UPLOADED)
        assert flashed["image"] == "other.img" and flashed["sha256"] is None

    def test_through_the_controller(self, manager, clock, tmp_path):
        """A real flash through SDWireController: the uploaded file gets its
        recorded hash; a copy of it with the same name elsewhere doesn't."""
        import os
        import shutil

        from labctl.core.images import file_id
        from labctl.sdwire.controller import SDWireController

        uploads, build = tmp_path / "uploads", tmp_path / "build"
        uploads.mkdir()
        build.mkdir()
        (uploads / "os.img").write_bytes(b"uploaded")
        shutil.copy2(uploads / "os.img", build / "os.img")
        self._upload(manager, "os.img", "ab" * 32, file_id(os.stat(uploads / "os.img")))
        ctrl = SDWireController(
            "sn", sbc=manager.get_sbc_by_name("pi-1"), db=manager.db
        )

        def fake(*args, **kwargs):
            args[-1]()
            return {"bytes_written": 8}

        sbc = manager.get_sbc_by_name("pi-1")
        with patch.object(SDWireController, "_flash_image", side_effect=fake):
            fd = os.open(uploads / "os.img", os.O_RDONLY)
            try:
                ctrl.flash_image("os.img", image_fd=fd)  # MCP: the bare name
            finally:
                os.close(fd)
            assert manager.observed_state(sbc)["image_flashed"]["sha256"] == "ab" * 32
            clock.advance(1)
            ctrl.flash_image(str(build / "os.img"))
        assert manager.observed_state(sbc)["image_flashed"]["sha256"] is None

    def test_recorded_hash_wins(self, manager, clock):
        self._upload(manager, "os.img", "ab" * 32)
        flashed = self._flashed(
            manager, "os.img", sha256="cd" * 32, file_id=self.UPLOADED
        )
        assert flashed["sha256"] == "cd" * 32


# ---------------------------------------------------------------------------
# activity_since_your_release: the #85 acceptance cases
# ---------------------------------------------------------------------------


class TestActivitySinceYourRelease:
    def test_same_custody_id_nothing_between(self, manager, clock):
        _claim(manager, custody="task-1")
        clock.advance(10)
        released = _release(manager)
        clock.advance(10)
        _claim(manager, session=MCP_B, custody="task-1")
        block = _custody(manager, "task-1")
        assert block == {
            "activity_since_your_release": False,
            "baseline": timeutil.iso(released.released_at),
            "history_complete": True,
        }
        assert len(timeutil.iso(released.released_at)) >= 26
        assert len(json.dumps(block)) < 200

    def test_another_custody_id_between(self, manager, clock):
        _claim(manager, custody="task-1")
        clock.advance(10)
        _release(manager)
        clock.advance(10)
        _claim(manager, session=MCP_B, custody="task-2", agent="bob", reason="fw")
        clock.advance(10)
        _release(manager, session=MCP_B, summary="reflashed", functional="yes")
        clock.advance(10)
        block = _custody(manager, "task-1")
        assert block["activity_since_your_release"] is True
        (holder,) = block["holders_since"]
        assert holder["custody_id"] == "task-2"
        assert holder["agent_name"] == "bob"
        assert holder["reason"] == "fw"
        assert holder["ended"] == "released"
        assert holder["statement"] == {
            "summary": "reflashed",
            "functional_state": None,
            "functional": "yes",
        }
        assert "note" not in holder

    @pytest.mark.parametrize("actor", ["cli:john", "web:alice", "api:alice"])
    def test_cli_web_rest_action_between(self, manager, clock, actor):
        _claim(manager, custody="task-1")
        clock.advance(10)
        _release(manager)
        clock.advance(10)
        _act(manager, "pi-1", actor, "power_cycle")
        _act(manager, "pi-1", actor, "power_cycle")
        _act(manager, "pi-1", actor, "sdwire_to_host")
        block = _custody(manager, "task-1")
        assert block["activity_since_your_release"] is True
        assert block["holders_since"] == []
        assert block["actions_since"] == [
            {"actor": actor, "counts": {"power_cycle": 2, "sdwire_to_host": 1}}
        ]

    def test_action_through_a_shared_outlet(self, manager, clock):
        for name in ("pi-1", "pi-2"):
            sbc = manager.get_sbc_by_name(name)
            manager.assign_power_plug(sbc.id, PlugType.KASA, "10.0.0.5", 3)
        _claim(manager, custody="task-1")
        clock.advance(10)
        _release(manager)
        clock.advance(10)
        _cycle(manager, "pi-2", "cli:john")
        # Recorded on both boards (pi-1's with via=pi-2)...
        rows = manager.db.execute(
            "SELECT entity_name FROM audit_log WHERE action = 'power_cycle'"
        )
        assert sorted(r[0] for r in rows) == ["pi-1", "pi-2"]
        block = _custody(manager, "task-1")
        assert block["activity_since_your_release"] is True
        # ...but counted once.
        assert block["actions_since"] == [
            {"actor": "cli:john", "counts": {"power_cycle": 1}, "via": "pi-2"}
        ]

    def test_own_cycle_on_a_shared_outlet_counted_once(self, manager, clock):
        for name in ("pi-1", "pi-2"):
            sbc = manager.get_sbc_by_name(name)
            manager.assign_power_plug(sbc.id, PlugType.KASA, "10.0.0.5", 3)
        _claim(manager, custody="task-1")
        clock.advance(10)
        _release(manager)
        clock.advance(10)
        _cycle(manager, "pi-1", "cli:john")  # on this board, echoed to pi-2
        block = _custody(manager, "task-1", full=True)
        assert block["actions_since"] == [
            {"actor": "cli:john", "counts": {"power_cycle": 1}}
        ]

    def test_action_through_a_shared_sdwire(self, manager, clock):
        sw = manager.create_sdwire_device(name="sw-1", serial_number="sn-1")
        for name in ("pi-1", "pi-2"):
            manager.assign_sdwire(manager.get_sbc_by_name(name).id, sw.id)
        _claim(manager, custody="task-1")
        clock.advance(10)
        _release(manager)
        clock.advance(10)
        from labctl.sdwire.controller import SDWireController

        ctrl = SDWireController(
            "sn-1", sbc=manager.get_sbc_by_name("pi-2"), db=manager.db
        )
        with audit.activity_context("api:alice", "api"):
            ctrl._run("sdwire_to_host", lambda touching: touching())
        block = _custody(manager, "task-1")
        assert block["activity_since_your_release"] is True
        assert block["actions_since"] == [
            {"actor": "api:alice", "counts": {"sdwire_to_host": 1}, "via": "pi-2"}
        ]

    def test_action_through_a_shared_serial_device(self, manager, clock):
        for name, alias in (("pi-1", "a"), ("pi-2", "b")):
            manager.assign_serial_port(
                manager.get_sbc_by_name(name).id,
                PortType.CONSOLE,
                "/dev/lab/shared-adapter",
                alias=alias,
                tcp_port=4100 if alias == "a" else 4101,
            )
        assert manager.sbcs_sharing_hardware_with("pi-1") == ["pi-2"]
        _claim(manager, custody="task-1")
        clock.advance(10)
        _release(manager)
        clock.advance(10)
        _act(manager, "pi-2", "cli:john", "serial_send", bytes_sent=4)
        block = _custody(manager, "task-1")
        assert block["actions_since"] == [
            {"actor": "cli:john", "counts": {"serial_send": 1}, "via": "pi-2"}
        ]

    def test_action_through_a_shared_relay_channel(self, manager, clock):
        from labctl.actuators.runtime import _audit_actuator_event

        # Two records for one relay board: channel 1 of each is one relay.
        bindings = []
        for name, record in (("pi-1", "relay-x"), ("pi-2", "relay-y")):
            a = manager.create_actuator(
                record, DriverName.LCUS1_SERIAL, device_path="/dev/lab/relay"
            )
            ch = manager.add_actuator_channel(a.id, 1)
            bindings.append(
                manager.create_binding(
                    manager.get_sbc_by_name(name).id,
                    "reset",
                    ch.id,
                    shape_mode=ShapeMode.MOMENTARY,
                    shape_active=ChannelState.CLOSED,
                )
            )
        assert manager.sbcs_sharing_hardware_with("pi-1") == ["pi-2"]
        _claim(manager, custody="task-1")
        clock.advance(10)
        _release(manager)
        clock.advance(10)
        b = manager.get_binding(bindings[1].id)
        a = manager.get_actuator_by_name("relay-y")
        with audit.activity_context("cli:john", "cli"):
            _audit_actuator_event(
                manager, "press", b, a, a.channels[0], ChannelState.CLOSED, ok=True
            )
        block = _custody(manager, "task-1")
        assert block["actions_since"] == [
            {"actor": "cli:john", "counts": {"press": 1}, "via": "pi-2"}
        ]

    def test_raw_actuator_set_on_a_bound_channel(self, manager, clock):
        from labctl.actuators.runtime import _audit_raw_actuator_set

        a = manager.create_actuator("relay-x", DriverName.LCUS1_SERIAL)
        ch = manager.add_actuator_channel(a.id, 1)
        manager.create_binding(
            manager.get_sbc_by_name("pi-1").id,
            "power",
            ch.id,
            shape_mode=ShapeMode.LATCH,
            shape_active=ChannelState.CLOSED,
        )
        _claim(manager, custody="task-1")
        clock.advance(10)
        _release(manager)
        clock.advance(10)
        with audit.activity_context("cli:john", "cli"):
            _audit_raw_actuator_set(
                manager, a, ch, ChannelState.CLOSED, ok=False, error="io"
            )
        block = _custody(manager, "task-1")
        assert block["actions_since"] == [
            {"actor": "cli:john", "counts": {"actuator_set": 1}}
        ]

    @pytest.mark.parametrize(
        "change, label",
        [
            (lambda m, s: m.update_sbc(s.id, description="new"), "update_sbc"),
            (
                lambda m, s: m.assign_power_plug(s.id, PlugType.TASMOTA, "10.1.1.1"),
                "assign_power_plug",
            ),
            (
                lambda m, s: m.assign_serial_port(s.id, PortType.CONSOLE, "/dev/x"),
                "assign_serial_port",
            ),
            (
                lambda m, s: m.assign_sdwire(
                    s.id, m.create_sdwire_device(name="w", serial_number="n").id
                ),
                "sdwire_assign",
            ),
        ],
    )
    def test_configuration_change_between(self, manager, clock, change, label):
        _claim(manager, custody="task-1")
        clock.advance(10)
        _release(manager)
        clock.advance(10)
        with audit.activity_context("cli:john", "cli"):
            change(manager, manager.get_sbc_by_name("pi-1"))
        block = _custody(manager, "task-1")
        assert block["activity_since_your_release"] is True
        (entry,) = block["actions_since"]
        assert entry["actor"] == "cli:john"
        assert label in entry["counts"]

    def test_console_reassigned_through_a_fresh_connection(
        self, manager, clock, tmp_path
    ):
        """Reassigning an existing port updates its row: the activity row
        carries the port's real id (lastrowid isn't it on an update), so
        custody sees the console change."""
        sbc = manager.get_sbc_by_name("pi-1")
        port = manager.assign_serial_port(sbc.id, PortType.CONSOLE, "/dev/x")
        _claim(manager, custody="task-1")
        clock.advance(10)
        _release(manager)
        clock.advance(10)
        other = ResourceManager(get_database(tmp_path / "lab.db"))
        with audit.activity_context("cli:john", "cli"):
            other.assign_serial_port(sbc.id, PortType.CONSOLE, "/dev/y")
        row = manager.db.execute_one(
            "SELECT entity_id FROM audit_log WHERE action = 'assign'"
            " AND entity_type = 'serial_port' ORDER BY id DESC LIMIT 1"
        )
        assert row["entity_id"] == port.id
        block = _custody(manager, "task-1")
        assert block["activity_since_your_release"] is True
        (entry,) = block["actions_since"]
        assert entry == {"actor": "cli:john", "counts": {"assign_serial_port": 1}}

    def test_plug_and_address_updates_log_their_own_ids(self, manager, tmp_path):
        """Re-assigning a plug or address updates its row: the activity row
        carries its real id, not lastrowid (0 on a fresh connection)."""
        from labctl.core.models import AddressType

        sbc = manager.get_sbc_by_name("pi-1")
        plug = manager.assign_power_plug(sbc.id, PlugType.TASMOTA, "10.0.0.1")
        addr = manager.set_network_address(sbc.id, AddressType.ETHERNET, "10.0.1.1")
        other = ResourceManager(get_database(tmp_path / "lab.db"))
        other.assign_power_plug(sbc.id, PlugType.TASMOTA, "10.0.0.2")
        other.set_network_address(sbc.id, AddressType.ETHERNET, "10.0.1.2")
        rows = manager.db.execute(
            "SELECT entity_type, entity_id FROM audit_log"
            " WHERE entity_type IN ('power_plug', 'network_address') ORDER BY id"
        )
        assert [(r["entity_type"], r["entity_id"]) for r in rows] == [
            ("power_plug", plug.id),
            ("network_address", addr.id),
            ("power_plug", plug.id),
            ("network_address", addr.id),
        ]

    def test_assign_to_a_port_since_removed(self, manager, clock):
        """An assign row whose port is gone is found by the board's name."""
        sbc = manager.get_sbc_by_name("pi-1")
        _claim(manager, custody="task-1")
        clock.advance(10)
        _release(manager)
        clock.advance(10)
        with audit.activity_context("cli:john", "cli"):
            manager.assign_serial_port(sbc.id, PortType.CONSOLE, "/dev/x")
            manager.remove_serial_port(sbc.id, PortType.CONSOLE)
        (entry,) = _custody(manager, "task-1")["actions_since"]
        assert entry["counts"] == {"assign_serial_port": 1, "remove_serial_port": 1}

    def test_configuration_removals_and_bindings_between(self, manager, clock):
        sbc = manager.get_sbc_by_name("pi-1")
        manager.assign_power_plug(sbc.id, PlugType.TASMOTA, "10.1.1.1")
        manager.assign_serial_port(sbc.id, PortType.CONSOLE, "/dev/x")
        sw = manager.create_sdwire_device(name="w", serial_number="n")
        manager.assign_sdwire(sbc.id, sw.id)
        a = manager.create_actuator("relay-x", DriverName.LCUS1_SERIAL)
        ch = manager.add_actuator_channel(a.id, 1)
        _claim(manager, custody="task-1")
        clock.advance(10)
        _release(manager)
        clock.advance(10)
        with audit.activity_context("web:alice", "web"):
            manager.remove_power_plug(sbc.id)
            manager.remove_serial_port(sbc.id, PortType.CONSOLE)
            manager.unassign_sdwire(sbc.id)
            b = manager.create_binding(
                sbc.id,
                "reset",
                ch.id,
                shape_mode=ShapeMode.MOMENTARY,
                shape_active=ChannelState.CLOSED,
            )
            manager.delete_binding(b.id)
        block = _custody(manager, "task-1", full=True)
        assert block["actions_since"] == [
            {
                "actor": "web:alice",
                "counts": {
                    "bind": 1,
                    "remove_power_plug": 1,
                    "remove_serial_port": 1,
                    "sdwire_unassign": 1,
                    "unbind": 1,
                },
            }
        ]

    def test_no_baseline(self, manager, clock):
        _claim(manager, session=MCP_B, custody="old", agent="ancient")
        clock.advance(10)
        _release(manager, session=MCP_B)
        clock.advance(31 * 86400)  # past the horizon: not listed
        _claim(manager, session=MCP_B, custody="recent", agent="bob")
        clock.advance(10)
        _release(manager, session=MCP_B)
        clock.advance(10)
        block = _custody(manager, "never-claimed")
        assert block["activity_since_your_release"] is True
        assert block["history_complete"] is False
        assert block["baseline"] is None
        assert [h["custody_id"] for h in block["holders_since"]] == ["recent"]

    def test_rename_after_baseline_counts_and_lookup_by_new_name(self, manager, clock):
        _claim(manager, custody="me")
        clock.advance(5)
        manager.release_claim("pi-1", MCP_A)
        clock.advance(5)
        with audit.activity_context("cli:eve", "cli"):
            manager.update_sbc(manager.get_sbc_by_name("pi-1").id, name="pi-renamed")
        blk = manager.get_custody("pi-renamed", "me", full=True)
        assert blk["baseline"] is not None
        assert blk["actions_since"] == [
            {"actor": "cli:eve", "counts": {"update_sbc": 1}}
        ]


class TestRetentionHorizon:
    """History older than the horizon may be pruned: custody says so."""

    def test_baseline_pruned_by_sweep(self, manager, clock):
        _claim(manager, custody="me")
        clock.advance(5)
        manager.release_claim("pi-1", MCP_A)
        clock.advance(31 * 86400)
        manager.sweep_claims(grace_seconds=60, prune_after_days=30)
        assert manager.db.execute_one("SELECT COUNT(*) FROM claims")[0] == 0
        blk = manager.get_custody("pi-1", "me")
        assert blk["baseline"] is None
        assert blk["history_complete"] is False
        assert blk["activity_since_your_release"] is True

    def test_claims_kept_longer_than_activity(self, manager, clock):
        _claim(manager, custody="me")
        clock.advance(5)
        manager.release_claim("pi-1", MCP_A)
        clock.advance(35 * 86400)
        manager.sweep_claims(grace_seconds=60, prune_after_days=60)
        blk = manager.get_custody("pi-1", "me", retention_days=60)
        assert blk["baseline"] is not None
        assert blk["history_complete"] is False
        assert blk["activity_since_your_release"] is True

    def test_exactly_at_horizon_is_complete(self, manager, clock):
        _claim(manager, custody="me")
        clock.advance(5)
        manager.release_claim("pi-1", MCP_A)
        clock.advance(30 * 86400)
        assert manager.get_custody("pi-1", "me")["history_complete"] is True
        clock.advance(0.001)
        assert manager.get_custody("pi-1", "me")["history_complete"] is False

    def test_baseline_just_inside_the_horizon(self, manager, clock):
        _claim(manager, custody="me")
        clock.advance(5)
        _release(manager)
        clock.advance(30 * 86400 - 10)
        block = _custody(manager, "me")
        assert block["history_complete"] is True
        assert block["activity_since_your_release"] is False

    def test_since_older_than_horizon(self, manager, clock):
        block = _custody(manager, "x", since=timeutil.now() - timedelta(days=31))
        assert block["history_complete"] is False
        assert block["activity_since_your_release"] is True

    def test_baseline_older_than_the_retention_horizon(self, manager, clock):
        _claim(manager, custody="task-1")
        clock.advance(10)
        released = _release(manager)
        clock.advance(31 * 86400)
        block = _custody(manager, "task-1")
        assert block["activity_since_your_release"] is True
        assert block["history_complete"] is False
        assert block["baseline"] == timeutil.iso(released.released_at)

    def test_retention_days_shortens_the_horizon(self, manager, clock):
        _claim(manager, custody="task-1")
        clock.advance(10)
        _release(manager)
        clock.advance(8 * 86400)
        assert _custody(manager, "task-1")["history_complete"] is True
        block = _custody(manager, "task-1", retention_days=7)
        assert block["history_complete"] is False
        assert block["activity_since_your_release"] is True
        # Never longer than the activity log is kept.
        clock.advance(25 * 86400)
        assert _custody(manager, "task-1", retention_days=90)["history_complete"] is (
            False
        )


class TestOrderingAtTheBaseline:
    def test_action_after_release_in_the_same_millisecond_counts(self, manager, clock):
        _claim(manager, custody="me")
        clock.advance(10)
        clock.now = clock.now.replace(microsecond=100)
        _release(manager)
        clock.advance(0.0005)  # .000600: after the release, same millisecond
        _act(manager, "pi-1", "cli:carol")
        block = _custody(manager, "me")
        assert block["activity_since_your_release"] is True
        assert block["actions_since"] == [
            {"actor": "cli:carol", "counts": {"power_cycle": 1}}
        ]

    def test_own_action_in_the_releases_millisecond_is_dropped(self, manager, clock):
        _claim(manager, custody="me")
        clock.advance(10)
        clock.now = clock.now.replace(microsecond=600)
        _act(manager, "pi-1", MCP_A)  # under the claim, logged at .000
        _release(manager)  # .000600
        assert _custody(manager, "me")["activity_since_your_release"] is False

    def test_holders_with_identical_timestamps_newest_first(self, manager, clock):
        """Frozen clock: the baseline release and both later claims have
        the same timestamps; claim order on the board decides."""
        _claim(manager, custody="me")
        _release(manager)
        for cid in ("x", "y"):
            _claim(manager, session=MCP_B, custody=cid, agent=cid)
            _release(manager, session=MCP_B)
        clock.advance(1)
        holders = _custody(manager, "me", full=True)["holders_since"]
        assert [h["custody_id"] for h in holders] == ["y", "x"]

    def test_claim_before_the_baseline_claim_not_listed(self, manager, clock):
        _claim(manager, session=MCP_B, custody="early")
        _release(manager, session=MCP_B)
        _claim(manager, custody="me")
        _release(manager)
        clock.advance(1)
        assert _custody(manager, "me", full=True)["holders_since"] == []

    def test_other_actor_same_microsecond_as_release_counts(self, manager, clock):
        _claim(manager, custody="me")
        clock.advance(5)
        manager.release_claim("pi-1", MCP_A)
        _act(manager, "pi-1", "cli:eve", "power_on")
        assert manager.get_custody("pi-1", "me")["activity_since_your_release"] is True

    def test_claim_release_reclaim_same_instant(self, manager, clock):
        _claim(manager, custody="me")
        manager.release_claim("pi-1", MCP_A)
        _claim(manager, session=MCP_B, custody="bob")
        manager.release_claim("pi-1", MCP_B)
        blk = manager.get_custody("pi-1", "me")
        assert [h["custody_id"] for h in blk["holders_since"]] == ["bob"]


class TestPreV16SecondPrecision:
    """A release stored before v16 (CURRENT_TIMESTAMP, to the second) ended
    somewhere in that second: the holder's own rows in it are its own."""

    def _pre_v16_release(self, manager, clock, actor):
        clock.now = clock.now.replace(microsecond=100000)
        c = _claim(manager, custody="me")
        clock.advance(0.5)
        _act(manager, "pi-1", actor, "power_off")
        clock.advance(0.3)
        manager.db.execute_modify(
            "UPDATE claims SET released_at = ?, release_reason = 'released',"
            " release_functional = 'unknown' WHERE id = ?",
            (timeutil.to_db_s(timeutil.now()), c.id),
        )
        clock.advance(10)
        return _custody(manager, "me", full=True)

    def test_holders_own_action_in_the_release_second_dropped(self, manager, clock):
        block = self._pre_v16_release(manager, clock, MCP_A)
        assert block["actions_since"] == [], block

    def test_strangers_action_in_that_second_counts(self, manager, clock):
        block = self._pre_v16_release(manager, clock, "cli:eve")
        assert block["actions_since"] == [
            {"actor": "cli:eve", "counts": {"power_off": 1}}
        ]

    def test_pre_v16_deadline_to_the_second(self, manager, clock):
        """The same for an expiry deadline stored to the second."""
        clock.now = clock.now.replace(microsecond=100000)
        c = _claim(manager, custody="me", seconds=60)
        deadline = timeutil.to_db_s(clock.now + timedelta(seconds=60))
        manager.db.execute_modify(
            "UPDATE claims SET expires_at = ? WHERE id = ?", (deadline, c.id)
        )
        clock.advance(60.5)  # past the stored deadline, inside its second
        _act(manager, "pi-1", MCP_A, "power_off")
        _act(manager, "pi-1", "cli:eve", "power_on")
        clock.advance(10)
        block = _custody(manager, "me", full=True)
        assert block["actions_since"] == [
            {"actor": "cli:eve", "counts": {"power_on": 1}}
        ]

    def test_v16_end_has_no_slack(self, manager, clock):
        """A v16 end is to the microsecond: an own action after it counts."""
        clock.now = clock.now.replace(microsecond=100000)
        _claim(manager, custody="me")
        clock.advance(0.3)
        _release(manager)
        clock.advance(0.3)
        _act(manager, "pi-1", MCP_A, "power_off")
        block = _custody(manager, "me", full=True)
        assert block["actions_since"] == [{"actor": MCP_A, "counts": {"power_off": 1}}]


# ---------------------------------------------------------------------------
# Holders and statements
# ---------------------------------------------------------------------------


class TestHolders:
    def _baseline(self, m, clock):
        _claim(m, custody="me")
        clock.advance(10)
        _release(m)
        clock.advance(10)

    def test_expired_claim_ended_without_statement(self, manager, clock):
        self._baseline(manager, clock)
        _claim(manager, session=MCP_B, custody="bob", agent="bob", seconds=60)
        clock.advance(200)
        manager.expire_stale_claims(grace_seconds=60)
        block = _custody(manager, "me")
        (holder,) = block["holders_since"]
        assert holder["ended"] == "expired"
        assert holder["statement"] is None
        assert holder["note"] == NOTE.format("expired")
        assert block["warning"] == (
            "last holder bob ended without a statement (expired); state unknown"
        )

    def test_expired_ended_at_its_deadline_not_the_sweep(self, manager, clock):
        self._baseline(manager, clock)
        claim = _claim(manager, session=MCP_B, custody="bob", seconds=60)
        clock.advance(3600)
        manager.expire_stale_claims(grace_seconds=60)
        (holder,) = _custody(manager, "me")["holders_since"]
        assert holder["ended_at"] == timeutil.iso(claim.expires_at)

    def test_unswept_expired_claim(self, manager, clock):
        self._baseline(manager, clock)
        _claim(manager, session=MCP_B, custody="bob", agent="bob", seconds=60)
        clock.advance(120)
        block = _custody(manager, "me")
        (holder,) = block["holders_since"]
        assert holder["ended"] == "expired"
        assert holder["note"] == NOTE.format("expired")

    def test_session_lost_claim(self, manager, clock):
        self._baseline(manager, clock)
        _claim(
            manager,
            session="mcp-stdio:999999999-1",
            custody="ghost",
            agent="ghost",
            seconds=60,
        )
        clock.advance(200)
        assert manager.release_dead_sessions(grace_seconds=60) == 1
        block = _custody(manager, "me")
        (holder,) = block["holders_since"]
        assert holder["ended"] == "session-lost"
        assert holder["statement"] is None
        assert holder["note"] == NOTE.format("session-lost")
        assert block["warning"] == (
            "last holder ghost ended without a statement (session-lost); "
            "state unknown"
        )

    def test_force_released_claim(self, manager, clock):
        self._baseline(manager, clock)
        _claim(manager, session=MCP_B, custody="bob", agent="bob")
        clock.advance(10)
        manager.force_release_claim("pi-1", "needed it", released_by="op")
        block = _custody(manager, "me")
        (holder,) = block["holders_since"]
        assert holder["ended"] == "force-released"
        assert holder["note"] == NOTE.format("force-released")
        assert "force-released" in block["warning"]

    def test_functional_no_drives_the_warning(self, manager, clock):
        self._baseline(manager, clock)
        _claim(manager, session=MCP_B, custody="bob", agent="bob")
        clock.advance(10)
        _release(
            manager,
            session=MCP_B,
            functional="no",
            functional_state="hangs in UEFI " + "x" * 300,
        )
        block = _custody(manager, "me")
        assert block["warning"].startswith(
            "last holder bob released it as not functional: hangs in UEFI x"
        )
        quoted = block["warning"].split(": ", 1)[1]
        # COMPACT_CAPS.warning_state: 40 bytes of JSON, "…" (\u2026) 6.
        assert quoted == "hangs in UEFI " + "x" * 20 + "…"
        full = _custody(manager, "me", full=True)["warning"]
        assert full.split(": ", 1)[1] == "hangs in UEFI " + "x" * 100 + "…"

    def test_functional_no_without_a_state(self, manager, clock):
        self._baseline(manager, clock)
        _claim(manager, session=MCP_B, custody="bob", agent="bob")
        _release(manager, session=MCP_B, functional="no")
        assert _custody(manager, "me")["warning"] == (
            "last holder bob released it as not functional"
        )

    @pytest.mark.parametrize("functional", ["yes", "unknown"])
    def test_no_warning_after_a_statement(self, manager, clock, functional):
        self._baseline(manager, clock)
        _claim(manager, session=MCP_B, custody="bob")
        _release(manager, session=MCP_B, functional=functional)
        assert "warning" not in _custody(manager, "me")
        assert "warning" not in _custody(manager, "me", full=True)

    def test_warning_without_activity(self, manager, clock):
        # Your own claim expired: nobody came since, but its state is unknown.
        _claim(manager, custody="me", agent="me-bot", seconds=60)
        clock.advance(200)
        manager.expire_stale_claims(grace_seconds=60)
        block = _custody(manager, "me")
        assert block["activity_since_your_release"] is False
        # Without activity the last ended claim is the caller's own: said
        # so, which keeps the block short.
        assert block["warning"] == (
            "your last claim ended without a statement (expired); state unknown"
        )
        full = _custody(manager, "me", full=True)
        assert full["warning"] == block["warning"]  # own, in every mode

    def test_board_held_by_someone_else_now(self, manager, clock):
        self._baseline(manager, clock)
        _claim(manager, session=MCP_B, custody="bob", agent="bob")
        clock.advance(5)
        _act(manager, "pi-1", MCP_B, "power_cycle")  # under bob's claim
        block = _custody(manager, "me", full=True)
        (holder,) = block["holders_since"]
        assert holder["ended"] == "active"
        assert holder["ended_at"] is None
        assert holder["statement"] is None
        assert "note" not in holder and "observed" not in holder
        assert block["actions_since"] == []
        assert block["activity_since_your_release"] is True

    def test_holders_newest_first_and_observed(self, manager, clock):
        self._baseline(manager, clock)
        for name in ("h1", "h2", "h3"):
            _claim(manager, session=MCP_B, custody=name, agent=name)
            clock.advance(5)
            _release(manager, session=MCP_B, summary=f"by {name}")
            clock.advance(5)
        full = _custody(manager, "me", full=True)
        assert [h["custody_id"] for h in full["holders_since"]] == ["h3", "h2", "h1"]
        assert all("observed" in h for h in full["holders_since"])
        compact = _custody(manager, "me")
        assert "observed" in compact["holders_since"][0]
        assert all("observed" not in h for h in compact["holders_since"][1:])

    def test_holder_window_overlapping_the_baseline(self, manager, clock):
        _claim(manager, sbc="pi-1", custody="me")
        clock.advance(10)
        _release(manager)
        # A claim that ended before the baseline isn't listed.
        _claim(manager, session=MCP_B, custody="before", seconds=60)
        manager.release_claim("pi-1", MCP_B)
        block = _custody(
            manager, "me", since=timeutil.now() + timedelta(seconds=1), full=True
        )
        assert block["holders_since"] == []

    def test_last_fingerprint(self, manager, clock):
        self._baseline(manager, clock)
        _claim(manager, session=MCP_B, custody="bob")
        _release(manager, session=MCP_B, fingerprint={"esp": "1"})
        clock.advance(5)
        _claim(manager, session=MCP_B, custody="carol", seconds=60)
        clock.advance(200)
        manager.expire_stale_claims(grace_seconds=60)  # no statement: skipped
        assert _custody(manager, "me")["last_fingerprint"] == {"esp": "1"}
        assert _custody(manager, "me", full=True)["last_fingerprint"] == {"esp": "1"}

    def test_last_fingerprint_of_a_plain_release_is_null(self, manager, clock):
        self._baseline(manager, clock)
        _claim(manager, session=MCP_B, custody="bob")
        _release(manager, session=MCP_B)
        assert _custody(manager, "me", full=True)["last_fingerprint"] is None

    def test_own_expired_unswept_warning_in_unchanged_block(self, manager, clock):
        c = _claim(manager, custody="me", seconds=60)
        clock.advance(120)
        blk = manager.get_custody("pi-1", "me")
        assert blk["activity_since_your_release"] is False
        assert blk["baseline"] == timeutil.iso(c.expires_at)
        assert "your last claim ended without a statement (expired)" in blk["warning"]
        assert len(json.dumps(blk)) < CUSTODY_UNCHANGED_MAX_CHARS

    def test_others_expired_swept_then_reclaimed_by_me(self, manager, clock):
        _claim(manager, custody="me")
        clock.advance(5)
        manager.release_claim("pi-1", MCP_A)
        clock.advance(5)
        _claim(manager, session=MCP_B, custody="bob", agent="bob", seconds=60)
        clock.advance(500)
        _claim(manager, custody="me", session="mcp-stdio:3-3")  # sweeps bob inline
        blk = manager.get_custody("pi-1", "me")
        (h,) = blk["holders_since"]
        assert h["ended"] == "expired" and h["statement"] is None
        assert "ended without a statement (expired)" in blk["warning"]

    def test_late_sweep_then_self_reclaim(self, manager, clock):
        c = _claim(manager, custody="me", seconds=60, agent="me-bot")
        clock.advance(1000)
        manager.expire_stale_claims(grace_seconds=60)
        clock.advance(100)
        _claim(manager, session=MCP_B, custody="me")
        block = _custody(manager, "me")
        assert block["baseline"] == timeutil.iso(c.expires_at)
        assert block["activity_since_your_release"] is False
        assert "ended without a statement (expired)" in block["warning"]

    def test_reclaim_sweeps_inline(self, manager, clock):
        c = _claim(manager, custody="me", seconds=60)
        clock.advance(500)
        _claim(manager, session=MCP_B, custody="me")  # replaces the expired one
        full = _custody(manager, "me", full=True)
        assert full["baseline"] == timeutil.iso(c.expires_at)
        assert full["holders_since"] == []


class TestOwnClaimNamedInEveryMode:
    def test_own_expired_with_activity(self, manager, clock):
        _claim(manager, custody="me", seconds=60, agent="me-bot")
        clock.advance(120)
        _act(manager, "pi-1", "cli:eve")
        for full in (False, True):
            blk = manager.get_custody("pi-1", "me", full=full)
            assert blk["activity_since_your_release"] is True
            assert blk["warning"] == (
                "your last claim ended without a statement (expired); " "state unknown"
            )

    def test_own_not_functional_with_activity(self, manager, clock):
        _claim(manager, custody="me", agent="me-bot")
        manager.release_claim(
            "pi-1",
            MCP_A,
            statement=ReleaseStatement(functional="no", functional_state="no boot"),
        )
        clock.advance(5)
        _act(manager, "pi-1", "cli:eve")
        for full in (False, True):
            blk = manager.get_custody("pi-1", "me", full=full)
            assert blk["warning"] == "you released it as not functional: no boot"

    def test_someone_elses_is_named(self, manager, clock):
        _claim(manager, custody="me")
        manager.release_claim("pi-1", MCP_A)
        clock.advance(5)
        _claim(manager, session=MCP_B, custody="bob", agent="bob", seconds=60)
        clock.advance(120)
        for full in (False, True):
            blk = manager.get_custody("pi-1", "me", full=full)
            assert blk["warning"].startswith("last holder bob ended")


# ---------------------------------------------------------------------------
# Attribution of actions
# ---------------------------------------------------------------------------


class TestAttribution:
    def test_own_work_under_own_claims_is_dropped(self, manager, clock):
        _claim(manager, custody="me")
        clock.advance(1)
        _act(manager, "pi-1", MCP_A, "power_cycle")
        clock.advance(1)
        _release(manager)
        clock.advance(1)
        _claim(manager, custody="me")  # the current claim
        clock.advance(1)
        _act(manager, "pi-1", MCP_A, "flash_image")
        block = _custody(manager, "me", full=True)
        assert block["actions_since"] == []
        assert block["activity_since_your_release"] is False

    def test_caller_action_between_its_claims_counts(self, manager, clock):
        _claim(manager, custody="me")
        clock.advance(1)
        _release(manager)
        clock.advance(1)
        _act(manager, "pi-1", MCP_A, "power_cycle")  # no claim held
        block = _custody(manager, "me")
        assert block["actions_since"] == [
            {"actor": MCP_A, "counts": {"power_cycle": 1}}
        ]

    def test_rows_under_a_listed_holder_are_attributed(self, manager, clock):
        _claim(manager, custody="me")
        clock.advance(1)
        _release(manager)
        clock.advance(1)
        _claim(manager, session=MCP_B, custody="bob")
        clock.advance(1)
        _act(manager, "pi-1", MCP_B, "power_cycle")
        clock.advance(1)
        _release(manager, session=MCP_B)
        clock.advance(1)
        _act(manager, "pi-1", MCP_B, "power_off")  # after bob's claim
        block = _custody(manager, "me", full=True)
        assert len(block["holders_since"]) == 1
        assert block["actions_since"] == [{"actor": MCP_B, "counts": {"power_off": 1}}]

    def test_owner_matches_rest_actions_to_an_mcp_http_claim(self, manager, clock):
        _claim(manager, custody="me")
        clock.advance(1)
        _release(manager)
        clock.advance(1)
        _claim(
            manager,
            session="mcp-http:7-7:alice",
            kind="mcp-http",
            owner="alice",
            custody="alice-task",
        )
        clock.advance(1)
        _act(manager, "pi-1", "api:alice", "power_cycle")
        _act(manager, "pi-1", "mcp-http:8-8:alice", "power_off")  # restarted server
        _act(manager, "pi-1", "api:bob", "power_on")
        block = _custody(manager, "me", full=True)
        assert block["actions_since"] == [
            {"actor": "api:bob", "counts": {"power_on": 1}}
        ]

    def test_cli_actor_maps_to_its_cli_claim(self, manager, clock):
        _claim(manager, custody="me")
        clock.advance(1)
        _release(manager)
        clock.advance(1)
        with audit.activity_context("cli:john", "cli"):
            _claim(manager, session=cli_session_id("john"), kind="cli")
        clock.advance(1)
        _act(manager, "pi-1", "cli:john", "power_cycle")
        _act(manager, "pi-1", "cli:jo", "power_off")  # another user
        block = _custody(manager, "me", full=True)
        assert [h["custody_id"] for h in block["holders_since"]] == ["cli:john"]
        assert block["actions_since"] == [
            {"actor": "cli:jo", "counts": {"power_off": 1}}
        ]

    def test_forbidden_rows_not_counted(self, manager, clock):
        _claim(manager, custody="me")
        clock.advance(1)
        _release(manager)
        clock.advance(1)
        _act(manager, "pi-1", "cli:john", "power_cycle", result="forbidden")
        manager.record_claim_refusal("pi-1", "claimed", attempted="power_cycle")
        block = _custody(manager, "me", full=True)
        assert block["actions_since"] == []
        assert block["activity_since_your_release"] is False

    @pytest.mark.parametrize("result", ["error", "interrupted"])
    def test_error_and_interrupted_rows_counted(self, manager, clock, result):
        _claim(manager, custody="me")
        clock.advance(1)
        _release(manager)
        clock.advance(1)
        _act(manager, "pi-1", "cli:john", "flash_image", result=result)
        block = _custody(manager, "me")
        assert block["actions_since"] == [
            {"actor": "cli:john", "counts": {"flash_image": 1}}
        ]

    def test_own_strap_rows_not_counted_or_read(self, manager, clock):
        """A board's own pre_power strap rows (a binding of it, or a deleted
        one by its name) don't count on it, and the query leaves them out;
        with a board whose name extends this one's ("pi-1:x"), the name
        range isn't used, so that board's rows aren't hidden."""
        _claim(manager, custody="me")
        clock.advance(1)
        _release(manager)
        clock.advance(1)
        sbc = manager.get_sbc_by_name("pi-1")
        board_map = manager._custody_board_map(sbc)

        def strap_rows():
            start = timeutil.now() - timedelta(seconds=5)
            rows = manager._custody_activity(start, board_map)
            return [r for r in rows if r["action"] == "pre_power_apply"]

        manager.db.execute_insert(
            "INSERT INTO audit_log (action, entity_type, entity_id, entity_name,"
            " logged_at, actor, source, result)"
            " VALUES ('pre_power_apply', 'binding', 999, 'pi-1:strap', ?,"
            " 'cli:x', 'cli', 'ok')",
            (timeutil.to_db_ms(timeutil.now()),),
        )
        assert strap_rows() == []
        assert _custody(manager, "me")["activity_since_your_release"] is False
        manager.create_sbc(name="pi-1:x")
        board_map = manager._custody_board_map(sbc)
        assert [r["entity_name"] for r in strap_rows()] == ["pi-1:strap"]
        # Read now, still not counted: it is the board's own (counted_rows).
        assert _custody(manager, "me")["activity_since_your_release"] is False

    def test_reads_and_claim_events_dont_count(self, manager, clock):
        _claim(manager, custody="me")
        clock.advance(1)
        _release(manager)
        clock.advance(1)
        _act(manager, "pi-1", "cli:john", "pre_power_apply")
        _act(manager, "pi-1", "cli:john", "claim_override")
        _act(manager, "pi-2", "cli:john", "power_cycle")  # another board
        assert _custody(manager, "me", full=True)["actions_since"] == []

    def test_actions_grouped_and_sorted(self, manager, clock):
        manager.assign_power_plug(
            manager.get_sbc_by_name("pi-1").id, PlugType.TASMOTA, "10.0.0.1"
        )
        manager.assign_power_plug(
            manager.get_sbc_by_name("pi-2").id, PlugType.TASMOTA, "10.0.0.1"
        )
        _claim(manager, custody="me")
        clock.advance(1)
        _release(manager)
        clock.advance(1)
        _act(manager, "pi-1", "web:zed", "power_on")
        _act(manager, "pi-2", "cli:amy", "power_on")
        _act(manager, "pi-1", "cli:amy", "sdwire_update")
        _act(manager, "pi-1", "cli:amy", "boot_test")
        block = _custody(manager, "me", full=True)
        assert block["actions_since"] == [
            {"actor": "cli:amy", "counts": {"boot_test": 1, "sdwire_update": 1}},
            {"actor": "cli:amy", "counts": {"power_on": 1}, "via": "pi-2"},
            {"actor": "web:zed", "counts": {"power_on": 1}},
        ]

    def test_own_expired_then_own_action_after_deadline_counts(self, manager, clock):
        _claim(manager, custody="me", seconds=60)
        clock.advance(61)
        _act(manager, "pi-1", MCP_A, "power_off")
        blk = manager.get_custody("pi-1", "me", full=True)
        assert blk["actions_since"] == [{"actor": MCP_A, "counts": {"power_off": 1}}]

    def test_holder_action_after_its_deadline_counts(self, manager, clock):
        _claim(manager, custody="me", seconds=60)
        clock.advance(120)  # past the deadline, inside the grace, not swept
        _act(manager, "pi-1", MCP_A, "power_off")
        clock.advance(500)
        manager.expire_stale_claims(grace_seconds=60)
        assert _custody(manager, "me")["actions_since"] == [
            {"actor": MCP_A, "counts": {"power_off": 1}}
        ]

    def test_third_party_during_another_holders_claim(self, manager, clock):
        _claim(manager, custody="me")
        clock.advance(5)
        _release(manager)
        clock.advance(5)
        _claim(manager, session=cli_session_id("bob"), kind="cli", custody="bob")
        _act(manager, "pi-1", "cli:bob", "power_on")
        _act(manager, "pi-1", "cli:carol", "power_off")
        _act(manager, "pi-1", "api:dave", "power_off", result="forbidden")
        clock.advance(5)
        manager.release_claim("pi-1", cli_session_id("bob"))
        assert _custody(manager, "me", full=True)["actions_since"] == [
            {"actor": "cli:carol", "counts": {"power_off": 1}}
        ]

    def test_bob_action_in_same_ms_as_his_claim_is_his(self, manager, clock):
        _claim(manager, custody="me")
        clock.advance(5)
        manager.release_claim("pi-1", MCP_A)
        clock.advance(5)
        _claim(manager, session=MCP_B, custody="bob")
        _act(manager, "pi-1", MCP_B, "power_on")
        blk = manager.get_custody("pi-1", "me", full=True)
        assert blk["actions_since"] == []


class TestMcpHttpSessionsUnderOneUser:
    """Two MCP HTTP connections under one user share one claim session ID
    (D015). The MCP surface passes each connection its own default
    custody id, so they are two holders. An action is tied to a claim by
    the claim checks' rule, not by custody id, so session B's action
    during A's claim is A's."""

    S = "mcp-http:1-1:alice"

    def _claim_as(self, manager, custody):
        _claim(manager, session=self.S, kind="mcp-http", owner="alice", custody=custody)

    def test_different_holders(self, manager, clock):
        a, b = f"{HTTP}#sess-a", f"{HTTP}#sess-b"
        _claim(manager, session=HTTP, kind="mcp-http", owner="alice", default=a)
        clock.advance(5)
        manager.release_claim("pi-1", HTTP, owner="alice")
        clock.advance(5)
        cb = _claim(
            manager, session=HTTP, kind="mcp-http", owner="alice", default=b, agent="b"
        )
        assert cb.custody_id == b
        clock.advance(5)
        manager.release_claim(
            "pi-1", HTTP, owner="alice", statement=ReleaseStatement(summary="b did x")
        )
        clock.advance(5)
        blk = manager.get_custody("pi-1", a, full=True)
        assert blk["activity_since_your_release"] is True
        assert [h["custody_id"] for h in blk["holders_since"]] == [b]
        assert blk["holders_since"][0]["statement"]["summary"] == "b did x"
        # Compact cuts the id in the middle: its tail tells B apart.
        (h,) = manager.get_custody("pi-1", a)["holders_since"]
        assert h["custody_id"].endswith("alice#sess-b")
        assert manager.get_custody("pi-1", b)["activity_since_your_release"] is False

    def test_b_action_without_claim_between_counts_for_a(self, manager, clock):
        a = f"{HTTP}#sess-a"
        _claim(manager, session=HTTP, kind="mcp-http", owner="alice", default=a)
        clock.advance(5)
        manager.release_claim("pi-1", HTTP, owner="alice")
        clock.advance(5)
        _act(manager, "pi-1", HTTP, "power_off")  # session B: same actor string
        blk = manager.get_custody("pi-1", a, full=True)
        assert blk["activity_since_your_release"] is True
        assert blk["actions_since"] == [{"actor": HTTP, "counts": {"power_off": 1}}]

    def test_b_active_now_is_listed_for_a(self, manager, clock):
        a, b = f"{HTTP}#a", f"{HTTP}#b"
        _claim(manager, session=HTTP, kind="mcp-http", owner="alice", default=a)
        clock.advance(5)
        manager.release_claim("pi-1", HTTP, owner="alice")
        clock.advance(5)
        _claim(manager, session=HTTP, kind="mcp-http", owner="alice", default=b)
        blk = manager.get_custody("pi-1", a)
        assert blk["holders_since"][0]["ended"] == "active"
        assert "note" not in blk["holders_since"][0]

    def test_explicit_custody_ids_are_different_holders_same_owner(
        self, manager, clock
    ):
        """Two MCP HTTP connections of one user share a claim session; with
        the per-connection custody_id the MCP surface passes, they are two
        holders while claim enforcement sees one owner."""
        http = dict(session=self.S, kind="mcp-http", owner="alice")
        _claim(manager, custody="A", **http)
        clock.advance(5)
        _release(manager, session=self.S, owner="alice")
        clock.advance(5)
        b = _claim(manager, custody="B", agent="agent-b", **http)
        assert ClaimActor(self.S, owner="alice").holds(b)
        assert ClaimActor("mcp-http:9-9:alice", owner="alice").holds(b)
        _act(manager, "pi-1", self.S, "power_cycle")
        clock.advance(5)
        _release(manager, session=self.S, owner="alice")
        clock.advance(5)
        block = _custody(manager, "A")
        assert [h["custody_id"] for h in block["holders_since"]] == ["B"]
        assert block["actions_since"] == []  # B's cycle is B's

    def test_session_bs_action_during_as_claim_is_as(self, manager, clock):
        self._claim_as(manager, "A")
        clock.advance(5)
        _release(manager, session=self.S, owner="alice")
        clock.advance(5)
        self._claim_as(manager, "A")
        clock.advance(1)
        _act(manager, "pi-1", self.S, "power_off")  # session B
        block = _custody(manager, "A", full=True)
        assert block["actions_since"] == []
        assert block["activity_since_your_release"] is False

    def test_for_b_it_is_under_as_claim(self, manager, clock):
        self._claim_as(manager, "B")
        clock.advance(5)
        _release(manager, session=self.S, owner="alice")
        clock.advance(5)
        self._claim_as(manager, "A")
        clock.advance(1)
        _act(manager, "pi-1", self.S, "power_off")  # session B
        block = _custody(manager, "B", full=True)
        assert [h["custody_id"] for h in block["holders_since"]] == ["A"]
        assert block["actions_since"] == []

    def test_same_user_unclaimed_action_between_claims_counts(self, manager, clock):
        self._claim_as(manager, "A")
        clock.advance(5)
        _release(manager, session=self.S, owner="alice")
        clock.advance(5)
        _act(manager, "pi-1", self.S, "power_off")  # session B, no claim
        _act(manager, "pi-1", "api:alice", "power_on")
        block = _custody(manager, "A", full=True)
        assert block["activity_since_your_release"] is True
        assert {a["actor"] for a in block["actions_since"]} == {self.S, "api:alice"}


class TestAttributionScale:
    """Tying rows to claims: claims are indexed by holder identity, so the
    work grows with rows plus claims, not their product."""

    def _claims(self, manager, clock, count):
        sessions = []
        for i in range(count):
            s = f"mcp-stdio:{1000 + i}-1"
            _claim(manager, session=s, custody="me" if i % 2 else f"o{i}")
            clock.advance(1)
            _release(manager, session=s)
            clock.advance(1)
            sessions.append(s)
        return sessions

    def _insert(self, manager, rows):
        sbc = manager.get_sbc_by_name("pi-1")
        with manager.db.connect() as conn:
            conn.executemany(
                "INSERT INTO audit_log (action, entity_type, entity_id,"
                " entity_name, logged_at, actor, source, result)"
                " VALUES ('serial_send', 'sbc', ?, 'pi-1', ?, ?, 'cli', 'ok')",
                [(sbc.id, timeutil.to_db_ms(at), actor) for actor, at in rows],
            )

    def test_matching_cost_grows_with_rows_plus_claims(
        self, manager, clock, monkeypatch
    ):
        t0 = timeutil.now()
        clock.advance(1)
        sessions = self._claims(manager, clock, 40)
        claims, _ = _every_claim(manager, manager.get_sbc_by_name("pi-1").id)
        # Each holder acts under its claim (dropped) and after it (counted).
        after = timeutil.now()
        rows = []
        for j in range(4000):
            claim = claims[j % len(claims)]
            if j % 2:
                rows.append((claim.session_id, after))
            else:
                rows.append(
                    (claim.session_id, claim.acquired_at + timedelta(seconds=0.5))
                )
        self._insert(manager, rows)
        clock.advance(1)
        calls = {"for_activity": 0, "claim_keys": 0, "holds": 0}
        real_for = ClaimActor.for_activity.__func__
        real_keys = ClaimActor.claim_keys
        real_holds = ClaimActor.holds

        def counted(name, fn):
            def wrapper(*a, **kw):
                calls[name] += 1
                return fn(*a, **kw)

            return wrapper

        monkeypatch.setattr(
            ClaimActor, "for_activity", classmethod(counted("for_activity", real_for))
        )
        monkeypatch.setattr(
            ClaimActor, "claim_keys", staticmethod(counted("claim_keys", real_keys))
        )
        monkeypatch.setattr(ClaimActor, "holds", counted("holds", real_holds))
        block = manager.get_custody("pi-1", "me", since=t0, full=True)
        total = sum(sum(a["counts"].values()) for a in block["actions_since"])
        assert total == 2000
        # Odd rows (after each claim) fall on every other claim.
        acted_after = {claims[k].session_id for k in range(1, len(claims), 2)}
        assert {a["actor"] for a in block["actions_since"]} == acted_after
        # One identity lookup per distinct actor, one per claim: 40 + 40,
        # where rows x claims would be 160000.
        assert calls["for_activity"] <= len(sessions)
        assert calls["claim_keys"] <= len(claims)
        assert calls["holds"] == 0

    def test_index_agrees_with_the_rule(self, manager, clock):
        """The indexed match gives what the claim checks' rule gives pair
        by pair (actor_holds_claim within each claim's window)."""
        import random

        rng = random.Random(85)
        t0 = timeutil.now()
        clock.advance(1)
        actors = []
        for i in range(30):
            if i % 3 == 0:
                s, kind, owner, actor = f"mcp-stdio:{i}-1", "mcp-stdio", None, None
            elif i % 3 == 1:
                user = f"u{i % 4}"
                s, kind, owner = f"mcp-http:{i}-1:{user}", "mcp-http", user
                actor = f"api:{user}"
            else:
                user = f"c{i % 5}"
                s, kind, owner = cli_session_id(user), "cli", None
                actor = f"cli:{user}"
            _claim(manager, session=s, kind=kind, owner=owner, custody=f"k{i % 7}")
            clock.advance(rng.uniform(0.001, 3))
            _release(manager, session=s, owner=owner)
            clock.advance(rng.uniform(0, 2))
            actors += [s] + ([actor] if actor else [])
        now = timeutil.now()
        sbc = manager.get_sbc_by_name("pi-1")
        claims, to_the_second = _every_claim(manager, sbc.id)
        selection = select_claims(
            claims, to_the_second, "k3", since=t0, now=now, retention_days=30
        )
        span = (now - t0).total_seconds()
        rows = [
            Row(
                rng.choice(actors + ["cli:eve", "internal"]),
                floor_ms(t0 + timedelta(seconds=rng.uniform(0, span))),
                "power_on",
                None,
            )
            for _ in range(3000)
        ]
        candidates = [*selection.own, *selection.holders]
        expected = [
            r
            for r in rows
            if not any(
                floor_ms(c.acquired_at) <= r.at <= selection.until(c)
                and ClaimActor.for_activity(r.actor).holds(c)
                for c in candidates
            )
        ]
        assert 0 < len(expected) < len(rows)
        assert unattributed(rows, candidates, selection) == expected

    def test_busy_board(self, manager, clock):
        """Many claims and many rows: every stranger's row is counted."""
        self._claims(manager, clock, 100)
        now = timeutil.now()
        self._insert(
            manager,
            [("cli:eve", now - timedelta(milliseconds=i)) for i in range(10000)],
        )
        block = manager.get_custody("pi-1", "nobody", full=True)
        assert block["activity_since_your_release"] is True
        assert block["actions_since"] == [
            {"actor": "cli:eve", "counts": {"serial_send": 10000}}
        ]


# ---------------------------------------------------------------------------
# Shared hardware and configuration
# ---------------------------------------------------------------------------


class TestSharedHardware:
    """#84 §3: an action counts when it is on the board "or on hardware it
    shares". On a sharing board it counts only when it uses the shared
    hardware (custody.HARDWARE_USED)."""

    def test_flash_via_shared_sdwire_on_other_board(self, manager, clock):
        sw = manager.create_sdwire_device(name="sw", serial_number="sn")
        for n in ("pi-1", "pi-2"):
            manager.assign_sdwire(manager.get_sbc_by_name(n).id, sw.id)
        _claim(manager, custody="me")
        clock.advance(5)
        manager.release_claim("pi-1", MCP_A)
        clock.advance(5)
        _act(manager, "pi-2", "cli:eve", "flash_image", image="x.img")
        blk = manager.get_custody("pi-1", "me")
        assert blk["activity_since_your_release"] is True
        assert blk["actions_since"] == [
            {"actor": "cli:eve", "counts": {"flash_image": 1}, "via": "pi-2"}
        ]

    def test_unrelated_board_not_counted(self, manager, clock):
        manager.create_sbc(name="pi-3")
        _claim(manager, custody="me")
        clock.advance(5)
        manager.release_claim("pi-1", MCP_A)
        clock.advance(5)
        _act(manager, "pi-3", "cli:eve", "power_cycle")
        assert manager.get_custody("pi-1", "me")["activity_since_your_release"] is False

    def test_holder_of_other_board_under_its_claim_counts(self, manager, clock):
        for n in ("pi-1", "pi-2"):
            manager.assign_power_plug(
                manager.get_sbc_by_name(n).id, PlugType.KASA, "10.0.0.9", 1
            )
        _claim(manager, custody="me")
        clock.advance(5)
        manager.release_claim("pi-1", MCP_A)
        clock.advance(5)
        _claim(manager, sbc="pi-2", session=MCP_B, custody="other")
        _act(manager, "pi-2", MCP_B, "power_off")
        blk = manager.get_custody("pi-1", "me", full=True)
        assert blk["holders_since"] == []
        assert blk["actions_since"] == [
            {"actor": MCP_B, "counts": {"power_off": 1}, "via": "pi-2"}
        ]

    def test_outlet_echo_survives_the_sharer_moving_away(self, manager, clock):
        for name in ("pi-1", "pi-2"):
            sbc = manager.get_sbc_by_name(name)
            manager.assign_power_plug(sbc.id, PlugType.KASA, "10.0.0.5", 3)
        _claim(manager, custody="me")
        clock.advance(5)
        _release(manager)
        clock.advance(5)
        _cycle(manager, "pi-2", "cli:john")
        with audit.activity_context("cli:john", "cli"):
            manager.assign_power_plug(
                manager.get_sbc_by_name("pi-2").id, PlugType.KASA, "10.0.0.9", 1
            )
        block = _custody(manager, "me", full=True)
        assert block["actions_since"] == [
            {"actor": "cli:john", "counts": {"power_cycle": 1}, "via": "pi-2"}
        ]

    def _outlet(self, manager, *names):
        for name in names:
            manager.assign_power_plug(
                manager.get_sbc_by_name(name).id, PlugType.KASA, "10.9.9.9", 3
            )

    def _released(self, manager, clock):
        _claim(manager, custody="me")
        clock.advance(1)
        _release(manager)
        clock.advance(1)

    def _bind(self, manager, sbc, record, index, purpose):
        a = manager.get_actuator_by_name(record) or manager.create_actuator(
            record, DriverName.LCUS1_SERIAL, device_path="/dev/relay0"
        )
        ch = next((c for c in a.channels if c.channel_index == index), None)
        if ch is None:
            ch = manager.add_actuator_channel(a.id, index)
        return manager.create_binding(
            manager.get_sbc_by_name(sbc).id,
            purpose,
            ch.id,
            shape_mode=ShapeMode.LATCH,
            shape_active=ChannelState.CLOSED,
        )

    def test_unshared_hardware_of_a_sharing_board_does_not_count(self, manager, clock):
        """pi-1 and pi-2 share only a plug outlet. A serial write to pi-2's
        own console and a flash of pi-2's own SD card touch nothing pi-1
        shares."""
        self._outlet(manager, "pi-1", "pi-2")
        sw = manager.create_sdwire_device(name="sw-2", serial_number="sn2")
        manager.assign_sdwire(manager.get_sbc_by_name("pi-2").id, sw.id)
        self._released(manager, clock)
        _act(manager, "pi-2", "cli:eve", "flash_image", image="x.img")
        _act(manager, "pi-2", "cli:eve", "sdwire_to_dut")
        _act(manager, "pi-2", "cli:eve", "serial_send")
        block = _custody(manager, "me", full=True)
        assert block["actions_since"] == []
        assert block["activity_since_your_release"] is False

    def test_outlet_sharers_boot_test_counts(self, manager, clock):
        """boot_test power-cycles through the outlet."""
        self._outlet(manager, "pi-1", "pi-2")
        self._released(manager, clock)
        _act(manager, "pi-2", "cli:eve", "boot_test")
        assert _custody(manager, "me", full=True)["actions_since"] == [
            {"actor": "cli:eve", "counts": {"boot_test": 1}, "via": "pi-2"}
        ]

    def test_sdwire_sharers_boot_test_counts_only_if_it_deployed(self, manager, clock):
        """#97: pi-1 and pi-2 share only an SDWire. A row from before
        boot tests recorded what they touched, or a damaged one, counts:
        it may have deployed."""
        sw = manager.create_sdwire_device(name="sw", serial_number="sn")
        for n in ("pi-1", "pi-2"):
            manager.assign_sdwire(manager.get_sbc_by_name(n).id, sw.id)
        self._released(manager, clock)
        for touched in (["plug"], []):
            _act(manager, "pi-2", "cli:eve", "boot_test", touched=touched)
        assert _custody(manager, "me")["activity_since_your_release"] is False
        for touched in (["plug", "sdwire"], None, "plug", [1], ["card"], [{}]):
            _act(manager, "pi-2", "cli:eve", "boot_test", touched=touched)
        assert _custody(manager, "me", full=True)["actions_since"] == [
            {"actor": "cli:eve", "counts": {"boot_test": 6}, "via": "pi-2"}
        ]

    def test_serial_sharers_power_flash_and_boot_test_do_not_count(
        self, manager, clock
    ):
        """Only a write to the shared serial device counts; a boot test
        only reads the console."""
        for name, alias, port in (("pi-1", "a", 4100), ("pi-2", "b", 4101)):
            manager.assign_serial_port(
                manager.get_sbc_by_name(name).id,
                PortType.CONSOLE,
                "/dev/lab/shared-adapter",
                alias=alias,
                tcp_port=port,
            )
        self._released(manager, clock)
        _act(manager, "pi-2", "cli:eve", "power_off")
        _act(manager, "pi-2", "cli:eve", "flash_image", image="x.img")
        _act(manager, "pi-2", "cli:eve", "serial_send")
        _act(manager, "pi-2", "cli:eve", "boot_test")  # reads the console
        assert _custody(manager, "me", full=True)["actions_since"] == [
            {"actor": "cli:eve", "counts": {"serial_send": 1}, "via": "pi-2"}
        ]

    def test_shared_relay_channel_via_two_actuator_records(self, manager, clock):
        """A row naming the binding only (no id) is placed by its name."""
        self._bind(manager, "pi-1", "relay-a", 1, "recovery_mode")
        self._bind(manager, "pi-2", "relay-b", 1, "recovery_mode")
        self._released(manager, clock)
        with audit.activity_context("cli:eve", "cli"):
            audit.emit(
                manager.db,
                action="actuate",
                entity_type="binding",
                entity_name="pi-2:recovery_mode",
            )
        block = _custody(manager, "me", full=True)
        assert block["activity_since_your_release"] is True
        assert block["actions_since"] == [
            {"actor": "cli:eve", "counts": {"actuate": 1}, "via": "pi-2"}
        ]

    def test_sharing_boards_other_relay_channel_does_not_count(self, manager, clock):
        from labctl.actuators.runtime import (
            _audit_actuator_event,
            _audit_raw_actuator_set,
        )

        self._bind(manager, "pi-1", "relay-a", 1, "recovery_mode")
        shared = self._bind(manager, "pi-2", "relay-b", 1, "recovery_mode")
        own = self._bind(manager, "pi-2", "relay-b", 2, "reset")
        assert manager.hardware_sharers("pi-1")["relay"] == {"pi-2"}
        self._released(manager, clock)
        a = manager.get_actuator_by_name("relay-b")
        by_index = {c.channel_index: c for c in a.channels}
        with audit.activity_context("cli:eve", "cli"):
            for binding, index in ((own, 2), (shared, 1)):
                _audit_actuator_event(
                    manager,
                    "press",
                    manager.get_binding(binding.id),
                    a,
                    by_index[index],
                    ChannelState.CLOSED,
                    ok=True,
                )
            _audit_raw_actuator_set(
                manager, a, by_index[2], ChannelState.CLOSED, ok=True
            )
        assert _custody(manager, "me", full=True)["actions_since"] == [
            {"actor": "cli:eve", "counts": {"press": 1}, "via": "pi-2"}
        ]

    def test_hardware_sharers_per_kind(self, manager, clock):
        manager.create_sbc(name="pi-3")
        self._outlet(manager, "pi-1", "pi-2")
        sw = manager.create_sdwire_device(name="sw", serial_number="sn")
        for name in ("pi-1", "pi-3"):
            manager.assign_sdwire(manager.get_sbc_by_name(name).id, sw.id)
        assert manager.hardware_sharers("pi-1") == {
            "plug": {"pi-2"},
            "sdwire": {"pi-3"},
            "serial": set(),
            "relay": set(),
        }
        assert manager.sbcs_sharing_hardware_with("pi-1") == ["pi-2", "pi-3"]
        assert manager.hardware_sharers("nope") == {
            "plug": set(),
            "sdwire": set(),
            "serial": set(),
            "relay": set(),
        }

    def test_outlet_echo_kept_when_the_sharer_moves_outlet(self, manager, clock):
        """pi-1 and pi-2 share an outlet and a serial adapter. pi-2 is
        cycled (a copy is recorded on pi-1, via pi-2), then moves to another
        outlet. pi-2's own row no longer counts here (power needs the
        outlet), so the copy does: pi-1's power was switched."""
        for name, alias, port in (("pi-1", "a", 4100), ("pi-2", "b", 4101)):
            sbc = manager.get_sbc_by_name(name)
            manager.assign_power_plug(sbc.id, PlugType.KASA, "10.0.0.9", 2)
            manager.assign_serial_port(
                sbc.id, PortType.CONSOLE, "/dev/lab/shared", alias=alias, tcp_port=port
            )
        self._released(manager, clock)
        _cycle(manager, "pi-2", "cli:john")
        clock.advance(5)
        pi2 = manager.get_sbc_by_name("pi-2").id
        manager.remove_power_plug(pi2)
        manager.assign_power_plug(pi2, PlugType.KASA, "10.0.0.9", 5)
        block = _custody(manager, "me", full=True)
        assert block["activity_since_your_release"] is True
        assert block["actions_since"] == [
            {"actor": "cli:john", "counts": {"power_cycle": 1}, "via": "pi-2"}
        ]


class _Sink:
    """A TCP server standing in for ser2net: takes one connection and
    reads until the client closes it."""

    def __init__(self):
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(1)
        self.port = self.sock.getsockname()[1]
        self.got = b""
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self):
        try:
            conn, _ = self.sock.accept()
            conn.settimeout(2)
            while data := conn.recv(4096):
                self.got += data
            conn.close()
        except OSError:
            pass

    def close(self):
        self.thread.join(timeout=2)
        self.sock.close()


class TestEchoesOutliveSharing:
    """Custody counts an action on shared hardware through its echo, the
    copy recorded on each board sharing the hardware when it was touched
    (audit.record_on_sharers; what is recorded is tested with each module:
    test_sdwire, test_serial_capture, test_actuator_runtime,
    test_boot_test, test_hardware_events). Driven through the real action
    paths: the action still counts after the hardware stops being shared,
    and once while it is shared."""

    _outlet = TestSharedHardware._outlet
    _released = TestSharedHardware._released

    VIA_PI2 = {"actor": "cli:eve", "via": "pi-2"}

    def _counts(self, manager):
        return [
            a["counts"]
            for a in _custody(manager, "me", full=True)["actions_since"]
            if a["actor"] == "cli:eve"
        ]

    # --- SDWire --------------------------------------------------------

    def _sdwire(self, manager):
        sw = manager.create_sdwire_device(name="sw", serial_number="sn")
        for n in ("pi-1", "pi-2"):
            manager.assign_sdwire(manager.get_sbc_by_name(n).id, sw.id)

    def _controller(self, manager):
        from labctl.sdwire.controller import SDWireController

        return SDWireController(
            "sn", sbc=manager.get_sbc_by_name("pi-2"), db=manager.db
        )

    def _flash(self, manager):
        from labctl.sdwire.controller import SDWireController

        def fake(*args, **kwargs):  # (image, bs, timeout, name, fd, touching)
            args[-1]()
            return {"bytes_written": 1}

        with patch.object(SDWireController, "_flash_image", side_effect=fake):
            with audit.activity_context("cli:eve", "cli"):
                self._controller(manager).flash_image("/img/evil.img")

    def test_flash_via_other_board_then_unassigned(self, manager, clock):
        self._sdwire(manager)
        self._released(manager, clock)
        self._flash(manager)
        assert self._counts(manager) == [{"flash_image": 1}]  # once while shared
        clock.advance(1)
        manager.unassign_sdwire(manager.get_sbc_by_name("pi-2").id)
        block = _custody(manager, "me", full=True)
        assert block["activity_since_your_release"] is True
        assert block["actions_since"] == [
            {**self.VIA_PI2, "counts": {"flash_image": 1}}
        ]

    def test_switch_via_other_board_then_unassigned(self, manager, clock):
        self._sdwire(manager)
        self._released(manager, clock)
        ctrl = self._controller(manager)
        with patch.object(type(ctrl), "_get_device", return_value=MagicMock()):
            with audit.activity_context("cli:eve", "cli"):
                ctrl.switch_to_host()
        assert self._counts(manager) == [{"sdwire_to_host": 1}]
        clock.advance(1)
        manager.unassign_sdwire(manager.get_sbc_by_name("pi-2").id)
        assert self._counts(manager) == [{"sdwire_to_host": 1}]

    # --- serial --------------------------------------------------------

    def test_serial_write_via_other_board_then_port_removed(self, manager, clock):
        """A real send to a TCP server standing in for ser2net."""
        from labctl.serial.capture import port_target, send_serial_data

        sink = _Sink()
        try:
            for name, alias, port in (("pi-1", "a", 4100), ("pi-2", "b", sink.port)):
                manager.assign_serial_port(
                    manager.get_sbc_by_name(name).id,
                    PortType.CONSOLE,
                    "/dev/lab/shared",
                    alias=alias,
                    tcp_port=port,
                )
            self._released(manager, clock)
            port = manager.get_sbc_by_name("pi-2").console_port
            with audit.activity_context("cli:eve", "cli"):
                send_serial_data(
                    "127.0.0.1", sink.port, "ls", target=port_target(manager, port)
                )
        finally:
            sink.close()
        assert sink.got == b"ls\r\n"
        assert self._counts(manager) == [{"serial_send": 1}]
        clock.advance(1)
        manager.remove_serial_port(manager.get_sbc_by_name("pi-2").id, PortType.CONSOLE)
        block = _custody(manager, "me", full=True)
        assert block["activity_since_your_release"] is True
        assert {**self.VIA_PI2, "counts": {"serial_send": 1}} in block["actions_since"]

    # --- relay ---------------------------------------------------------

    def _relay(self, manager, monkeypatch):
        """pi-1 and pi-2 bound to one relay channel through two records
        for the same relay board, driven by a MockRelayDriver."""
        from labctl.actuators.mock import MockRelayDriver

        driver = MockRelayDriver(channel_count=4)
        monkeypatch.setattr(
            "labctl.actuators.runtime.get_driver", lambda *a, **k: driver
        )
        bindings = {}
        for name, record in (("pi-1", "relay-a"), ("pi-2", "relay-b")):
            relay = manager.create_actuator(
                record, DriverName.LCUS1_SERIAL, device_path="/dev/r0"
            )
            channel = manager.add_actuator_channel(relay.id, 1)
            bindings[name] = manager.create_binding(
                manager.get_sbc_by_name(name).id,
                "reset",
                channel.id,
                shape_mode=ShapeMode.MOMENTARY,
                shape_active=ChannelState.CLOSED,
                momentary_pulse_ms=1,
            )
        return bindings

    def test_relay_press_via_other_board_then_unbound(
        self, manager, clock, monkeypatch
    ):
        from labctl.actuators.runtime import press_binding

        bindings = self._relay(manager, monkeypatch)
        self._released(manager, clock)
        with audit.activity_context("cli:eve", "cli"):
            press_binding(
                manager,
                manager.get_binding(bindings["pi-2"].id),
                sleep_fn=lambda s: None,
            )
        assert self._counts(manager) == [{"press": 1}]
        clock.advance(1)
        manager.delete_binding(bindings["pi-2"].id)
        block = _custody(manager, "me", full=True)
        assert block["activity_since_your_release"] is True
        assert block["actions_since"] == [{**self.VIA_PI2, "counts": {"press": 1}}]

    def test_raw_channel_write_counts_once_then_after_unbinding(
        self, manager, clock, monkeypatch
    ):
        from labctl.actuators.runtime import _audit_raw_actuator_set

        bindings = self._relay(manager, monkeypatch)
        self._released(manager, clock)
        relay = manager.get_actuator_by_name("relay-a")
        with audit.activity_context("cli:eve", "cli"):
            _audit_raw_actuator_set(
                manager, relay, relay.channels[0], ChannelState.CLOSED, ok=True
            )
        assert self._counts(manager) == [{"actuator_set": 1}]
        clock.advance(1)
        manager.delete_binding(bindings["pi-1"].id)
        # Now through its echo, which names the channel, no board (#99).
        entry = {
            "actor": "cli:eve",
            "counts": {"actuator_set": 1},
            "via_relay": "relay-a[1]",
        }
        block = _custody(manager, "me", full=True)
        for actions in (
            block["actions_since"],
            block["actions_by_period"][0]["actions"],
            _custody(manager, "me")["actions_since"],
        ):
            assert [a for a in actions if a["actor"] == "cli:eve"] == [entry]

    @pytest.mark.parametrize("alias", ["bench", "pi-1", "pi-2"])
    def test_write_to_a_port_on_no_board(self, manager, clock, alias):
        """The echo names the port (#99). It counts once, as through the
        port, also when the port's alias is a board's name."""
        from types import SimpleNamespace

        for name, port in (("pi-1", 4100), ("pi-2", 4101)):
            manager.assign_serial_port(
                manager.get_sbc_by_name(name).id,
                PortType.CONSOLE,
                "/dev/lab/shared",
                tcp_port=port,
            )
        self._released(manager, clock)
        target = audit.Target(
            manager.db,
            SimpleNamespace(id=999, name=alias),
            "serial_port",
            sharers=lambda: manager.sbcs_sharing(serial_device_path="/dev/lab/shared"),
            port=alias,
        )
        with audit.activity_context("cli:eve", "cli"):
            target.run_shared("serial_send", lambda touching: touching())
        entry = {"actor": "cli:eve", "counts": {"serial_send": 1}, "via_port": alias}
        for name in ("pi-1", "pi-2"):
            block = _custody(manager, "me", sbc=name, full=True)
            sends = [a for a in block["actions_since"] if "serial_send" in a["counts"]]
            assert sends == [entry], name

    def test_write_to_an_unshared_port_named_like_the_board(self, manager, clock):
        """A port on no board and on no device of pi-1's, with pi-1's name
        as its alias: nothing was done to pi-1. A row from before port
        rows said so (``port``) still counts: pi-1 may have been on the
        device, and then got no echo."""
        self._released(manager, clock)
        for details, activity in (({"port": "pi-1"}, False), (None, True)):
            with audit.activity_context("cli:eve", "cli"):
                audit.emit(
                    manager.db,
                    action="serial_send",
                    entity_type="serial_port",
                    entity_id=999,
                    entity_name="pi-1",
                    details=details,
                )
            block = _custody(manager, "me")
            assert block["activity_since_your_release"] is activity

    # --- boot test -----------------------------------------------------

    def _boot_test(self, manager, deploy_fn=None):
        from labctl.serial.boot_test import BootTestResult, run_boot_test

        def fake(**kwargs):
            if deploy_fn:
                kwargs["deploy_fn"]()
            kwargs["power_cycle_fn"]()
            return BootTestResult(
                sbc_name="pi-2", expect_pattern="x", total_runs=1, timeout_per_run=1
            )

        with patch("labctl.serial.boot_test._run_boot_test", side_effect=fake):
            with audit.activity_context("cli:eve", "cli"):
                run_boot_test(
                    "pi-2",
                    "x",
                    "localhost",
                    4101,
                    lambda: True,
                    runs=1,
                    deploy_fn=deploy_fn,
                    target=audit.Target(manager.db, manager.get_sbc_by_name("pi-2")),
                )

    def test_boot_test_on_a_plug_sharer_counts(self, manager, clock):
        self._outlet(manager, "pi-1", "pi-2")
        self._released(manager, clock)
        self._boot_test(manager)
        assert self._counts(manager) == [{"boot_test": 1}]

    def test_boot_test_on_an_sdwire_sharer(self, manager, clock):
        """#97: not activity when it only power-cycled pi-2's own outlet.
        Once it deploys it is, once, and still after pi-2 gives up the
        SDWire."""
        self._sdwire(manager)
        self._released(manager, clock)
        self._boot_test(manager)
        assert _custody(manager, "me")["activity_since_your_release"] is False
        self._boot_test(manager, deploy_fn=lambda: None)
        assert self._counts(manager) == [{"boot_test": 1}]
        clock.advance(1)
        manager.unassign_sdwire(manager.get_sbc_by_name("pi-2").id)
        assert self._counts(manager) == [{"boot_test": 1}]

    def test_boot_test_echo_kept_when_only_the_sdwire_is_still_shared(
        self, manager, clock
    ):
        """It power-cycled the shared outlet, which pi-2 then left: pi-2's
        own row no longer counts through the SDWire they still share, so
        pi-1's echo does."""
        self._sdwire(manager)
        self._outlet(manager, "pi-1", "pi-2")
        self._released(manager, clock)
        self._boot_test(manager)
        assert self._counts(manager) == [{"boot_test": 1}]
        clock.advance(1)
        manager.remove_power_plug(manager.get_sbc_by_name("pi-2").id)
        assert self._counts(manager) == [{"boot_test": 1}]

    def test_boot_test_on_a_serial_only_sharer_is_not_activity(self, manager, clock):
        """It power-cycles pi-2's own outlet and only reads the console."""
        for name, port in (("pi-1", 4100), ("pi-2", 4101)):
            manager.assign_serial_port(
                manager.get_sbc_by_name(name).id,
                PortType.CONSOLE,
                "/dev/lab/shared",
                tcp_port=port,
            )
        self._released(manager, clock)
        self._boot_test(manager)
        block = _custody(manager, "me", full=True)
        assert block["activity_since_your_release"] is False
        assert block["actions_since"] == []

    # --- every kind ----------------------------------------------------

    def test_three_boards_on_an_outlet_count_once_after_one_leaves(
        self, manager, clock
    ):
        """pi-3 cycles the outlet it shares with pi-1 and pi-2, then
        leaves it: pi-1 counts its own echo, not pi-2's as well."""
        manager.create_sbc(name="pi-3")
        self._outlet(manager, "pi-1", "pi-2", "pi-3")
        self._released(manager, clock)
        _cycle(manager, "pi-3", "cli:eve")
        clock.advance(1)
        manager.remove_power_plug(manager.get_sbc_by_name("pi-3").id)
        block = _custody(manager, "me", full=True)
        assert block["actions_since"] == [
            {"actor": "cli:eve", "counts": {"power_cycle": 1}, "via": "pi-3"}
        ]

    def test_renamed_sharer_counts_once(self, manager, clock):
        """The echo names its origin by id (via_id): after pi-2 is renamed,
        its own row (placed by id) and pi-1's echo are still one action."""
        self._outlet(manager, "pi-1", "pi-2")
        self._released(manager, clock)
        _cycle(manager, "pi-2", "cli:eve")
        clock.advance(1)
        manager.update_sbc(manager.get_sbc_by_name("pi-2").id, name="pi-2b")
        assert self._counts(manager) == [{"power_cycle": 1}]

    def test_echo_without_via_id_dedupes_by_name(self, manager, clock):
        """An echo recorded before via_id (#57's outlet echoes) is matched
        to its origin by name."""
        self._outlet(manager, "pi-1", "pi-2")
        self._released(manager, clock)
        _act(manager, "pi-2", "cli:eve", "power_cycle")
        _act(manager, "pi-1", "cli:eve", "power_cycle", via="pi-2")
        assert self._counts(manager) == [{"power_cycle": 1}]
        clock.advance(1)
        manager.remove_power_plug(manager.get_sbc_by_name("pi-2").id)
        assert self._counts(manager) == [{"power_cycle": 1}]

    def test_hardware_shared_later_is_a_documented_false_positive(self, manager, clock):
        """custody.counted_rows: a row from before the boards shared the
        hardware is placed by the current configuration, so it counts (the
        safe direction). pi-2 cycled its own outlet, then moved onto
        pi-1's."""
        manager.assign_power_plug(
            manager.get_sbc_by_name("pi-1").id, PlugType.KASA, "10.0.0.5", 3
        )
        pi2 = manager.get_sbc_by_name("pi-2").id
        manager.assign_power_plug(pi2, PlugType.KASA, "10.0.0.9", 1)
        self._released(manager, clock)
        _cycle(manager, "pi-2", "cli:eve")
        assert _custody(manager, "me")["activity_since_your_release"] is False
        clock.advance(1)
        manager.remove_power_plug(pi2)
        manager.assign_power_plug(pi2, PlugType.KASA, "10.0.0.5", 3)
        block = _custody(manager, "me", full=True)
        assert {"actor": "cli:eve", "counts": {"power_cycle": 1}, "via": "pi-2"} in (
            block["actions_since"]
        )


class TestEchoOriginGone:
    """An action on a shared outlet counts once through its echo, also
    after the board it was made through is deleted or renamed."""

    def _cycled_via_pi2(self, manager, clock):
        TestSharedHardware._outlet(None, manager, "pi-1", "pi-2")
        TestSharedHardware._released(None, manager, clock)
        _cycle(manager, "pi-2", "cli:bob")

    def _total(self, manager):
        actions = _custody(manager, "me", full=True)["actions_since"]
        return sum(sum(a["counts"].values()) for a in actions)

    def test_origin_board_deleted(self, manager, clock):
        self._cycled_via_pi2(manager, clock)
        assert self._total(manager) == 1
        manager.delete_sbc(manager.get_sbc_by_name("pi-2").id)
        assert self._total(manager) == 1

    def test_origin_board_renamed(self, manager, clock):
        self._cycled_via_pi2(manager, clock)
        manager.update_sbc(manager.get_sbc_by_name("pi-2").id, name="pi-2-b")
        assert self._total(manager) == 1


class TestBindingRowsOfColonBoards:
    """A binding row is placed by the binding's id while it exists; a
    deleted binding's row by its name, the longest board name it starts
    with."""

    def _press(self, manager, binding_id, name):
        with audit.activity_context("cli:bob", "cli"):
            audit.emit(
                manager.db,
                action="press",
                entity_type="binding",
                entity_id=binding_id,
                entity_name=name,
            )

    def _presses(self, manager):
        actions = _custody(manager, "me", full=True)["actions_since"]
        return sum(a["counts"].get("press", 0) for a in actions)

    def _bound(self, manager, clock):
        manager.create_sbc(name="pi-1:b")
        binding = TestSharedHardware._bind(None, manager, "pi-1:b", "r", 1, "reset")
        TestSharedHardware._released(None, manager, clock)
        return binding

    def test_other_boards_binding_does_not_count(self, manager, clock):
        """Boards pi-1 and pi-1:b: a press on pi-1:b's binding
        (pi-1:b:reset) is not pi-1's."""
        binding = self._bound(manager, clock)
        self._press(manager, binding.id, "pi-1:b:reset")
        assert self._presses(manager) == 0

    def test_deleted_binding_placed_by_its_name(self, manager, clock):
        """Its board still exists: the longest board name wins."""
        binding = self._bound(manager, clock)
        self._press(manager, binding.id, "pi-1:b:reset")
        manager.delete_binding(binding.id)
        assert self._presses(manager) == 0

    def test_deleted_binding_of_this_board_counts(self, manager, clock):
        binding = self._bound(manager, clock)
        self._press(manager, 99999, "pi-1:reset")
        assert binding.id != 99999
        assert self._presses(manager) == 1

    def test_deleted_binding_and_board_is_a_false_positive(self, manager, clock):
        """The documented residual: the binding and its board are both
        gone, so "pi-1:b:reset" reads as pi-1's (the safe direction)."""
        binding = self._bound(manager, clock)
        self._press(manager, binding.id, "pi-1:b:reset")
        manager.delete_binding(binding.id)
        manager.delete_sbc(manager.get_sbc_by_name("pi-1:b").id)
        assert self._presses(manager) == 1


@pytest.fixture
def outlet_lab(tmp_path, clock):
    """Boards a and b on one plug outlet, c apart."""
    m = ResourceManager(get_database(tmp_path / "outlet.db"))
    for name in ("a", "b", "c"):
        m.create_sbc(name=name)
    for name in ("a", "b"):
        m.assign_power_plug(m.get_sbc_by_name(name).id, PlugType.TASMOTA, "10.0.0.5", 1)
    return m


class TestSharedOutletUnderAnotherBoardsClaim:
    def test_cycle_under_a_claim_on_the_sharing_board_counts_once(
        self, outlet_lab, clock
    ):
        """X claims only b and power-cycles it: a (on the same outlet)
        cycles too. For a's last holder that is one action, via b, and X
        is not a holder of a."""
        m = outlet_lab
        _claim(m, sbc="a", session="mcp-stdio:me-1", custody="me")
        clock.advance(1)
        _release(m, sbc="a", session="mcp-stdio:me-1")
        clock.advance(1)
        _claim(m, sbc="b", session="mcp-stdio:x-1", custody="x")
        clock.advance(1)
        _cycle(m, "b", "mcp-stdio:x-1")
        clock.advance(1)
        _release(m, sbc="b", session="mcp-stdio:x-1")
        clock.advance(1)
        block = m.get_custody("a", "me", full=True)
        assert block["activity_since_your_release"] is True
        assert block["holders_since"] == []
        assert block["actions_since"] == [
            {"actor": "mcp-stdio:x-1", "counts": {"power_cycle": 1}, "via": "b"}
        ]

    def test_own_cycle_through_the_sharing_board_while_holding_both(
        self, outlet_lab, clock
    ):
        m = outlet_lab
        _claim(m, sbc="a", session="mcp-stdio:me-1", custody="me")
        _claim(m, sbc="b", session="mcp-stdio:me-1", custody="me")
        clock.advance(1)
        _cycle(m, "b", "mcp-stdio:me-1")
        clock.advance(1)
        _release(m, sbc="b", session="mcp-stdio:me-1")
        _release(m, sbc="a", session="mcp-stdio:me-1")
        clock.advance(1)
        assert m.get_custody("a", "me")["activity_since_your_release"] is False


class TestSessionLostThenReclaim:
    def test_unchanged_block_with_a_long_id_and_session_lost(self, outlet_lab, clock):
        """Your own claim ended session-lost, with a 125-character
        custody_id: the block without activity still fits its bound."""
        m = outlet_lab
        custody = "task-" + "z" * 120
        _claim(
            m,
            sbc="c",
            session="mcp-http:9-9:alice",
            kind="mcp-http",
            owner="alice",
            custody=custody,
        )
        clock.advance(1)
        assert len(m.end_session_claims("mcp-http:9-9")) == 1
        clock.advance(1)
        block = m.get_custody("c", custody)
        assert block["activity_since_your_release"] is False
        assert block["warning"].startswith("your last claim")
        assert "session-lost" in block["warning"]
        assert len(json.dumps(block)) < CUSTODY_UNCHANGED_MAX_CHARS


class TestSinceBetweenHolders:
    def test_since_drops_the_earlier_holder(self, outlet_lab, clock):
        m = outlet_lab
        _claim(m, sbc="c", session="s1", custody="one")
        clock.advance(10)
        _release(m, sbc="c", session="s1")
        clock.advance(10)
        middle = timeutil.iso(timeutil.now())
        clock.advance(10)
        _claim(m, sbc="c", session="s2", custody="two")
        clock.advance(10)
        _release(m, sbc="c", session="s2", functional="no", summary="bad")
        clock.advance(1)
        block = m.get_custody("c", "me", since=middle, full=True)
        assert [h["custody_id"] for h in block["holders_since"]] == ["two"]
        assert block["history_complete"] is True
        assert "not functional" in block["warning"]


class TestConfigurationOfASharingBoard:
    """#84 §3 counts a change to *the board's* configuration and actions
    on hardware it shares: a sharing board's own configuration is
    neither."""

    @pytest.fixture
    def shared(self, manager, clock):
        for name in ("pi-1", "pi-2"):
            sbc = manager.get_sbc_by_name(name)
            manager.assign_power_plug(sbc.id, PlugType.KASA, "10.0.0.5", 3)
        a = manager.create_actuator("relay", DriverName.LCUS1_SERIAL)
        manager.add_actuator_channel(a.id, 1)
        _claim(manager, custody="me")
        clock.advance(5)
        _release(manager)
        clock.advance(5)
        return manager

    def _change(self, m, name):
        from labctl.core.models import AddressType

        sbc = m.get_sbc_by_name(name)
        ch = m.get_actuator_by_name("relay").channels[0]
        with audit.activity_context("cli:john", "cli"):
            m.set_network_address(sbc.id, AddressType.ETHERNET, "10.1.1.2")
            m.update_sbc(sbc.id, description="moved")
            b = m.create_binding(
                sbc.id,
                "reset",
                ch.id,
                shape_mode=ShapeMode.MOMENTARY,
                shape_active=ChannelState.CLOSED,
            )
            m.delete_binding(b.id)

    def test_sharers_configuration_not_counted(self, shared):
        self._change(shared, "pi-2")
        block = _custody(shared, "me", full=True)
        assert block["actions_since"] == []
        assert block["activity_since_your_release"] is False

    def test_own_configuration_counted(self, shared):
        self._change(shared, "pi-1")
        assert _custody(shared, "me", full=True)["actions_since"] == [
            {
                "actor": "cli:john",
                "counts": {
                    "bind": 1,
                    "set_network_address": 1,
                    "unbind": 1,
                    "update_sbc": 1,
                },
            }
        ]

    def test_sharers_hardware_still_counted(self, shared):
        _act(shared, "pi-2", "cli:john", "power_off")
        assert _custody(shared, "me")["actions_since"] == [
            {"actor": "cli:john", "counts": {"power_off": 1}, "via": "pi-2"}
        ]

    def test_config_actions_are_a_subset(self):
        assert CUSTODY_CONFIG_ACTIONS <= set(CUSTODY_ACTIONS)


class TestCascadedConfiguration:
    """A deletion that cascades a board's configuration away records it
    against the board, so custody sees it."""

    def _bound_relay(self, m, boards=("pi-1",)):
        a = m.create_actuator("relay", DriverName.LCUS1_SERIAL, device_path="/dev/r")
        for i, name in enumerate(boards, start=1):
            ch = m.add_actuator_channel(a.id, i)
            m.create_binding(
                m.get_sbc_by_name(name).id,
                "reset",
                ch.id,
                shape_mode=ShapeMode.MOMENTARY,
                shape_active=ChannelState.CLOSED,
            )
        return a

    def test_deleting_an_actuator_records_each_binding_removed(self, manager):
        a = self._bound_relay(manager, ("pi-1", "pi-2"))
        with audit.activity_context("cli:john", "cli"):
            assert manager.delete_actuator(a.id)
        rows = manager.db.execute(
            "SELECT action, entity_type, entity_name, actor FROM audit_log"
            " WHERE action = 'delete' ORDER BY id"
        )
        assert [tuple(r) for r in rows] == [
            ("delete", "binding", "pi-1:reset", "cli:john"),
            ("delete", "binding", "pi-2:reset", "cli:john"),
            ("delete", "actuator", "relay", "cli:john"),
        ]

    def test_deleting_the_actuator_of_a_binding_counts(self, manager, clock):
        a = self._bound_relay(manager)
        _claim(manager, custody="me")
        clock.advance(5)
        _release(manager)
        clock.advance(5)
        with audit.activity_context("cli:john", "cli"):
            assert manager.delete_actuator(a.id)
        assert manager.list_bindings(sbc_id=manager.get_sbc_by_name("pi-1").id) == []
        block = _custody(manager, "me")
        assert block["activity_since_your_release"] is True
        assert block["actions_since"] == [
            {"actor": "cli:john", "counts": {"unbind": 1}}
        ]

    def test_deleting_an_unbound_actuator_records_no_binding(self, manager):
        a = manager.create_actuator("spare", DriverName.LCUS1_SERIAL)
        manager.add_actuator_channel(a.id, 1)
        assert manager.delete_actuator(a.id)
        rows = manager.db.execute(
            "SELECT entity_type FROM audit_log WHERE action = 'delete'"
        )
        assert [r[0] for r in rows] == ["actuator"]

    def test_deleting_an_assigned_serial_device_is_refused(self, manager):
        """No silent cascade: a board's port keeps its adapter."""
        dev = manager.create_serial_device("adapter", "1-1.2")
        sbc = manager.get_sbc_by_name("pi-1")
        manager.assign_serial_port(
            sbc.id, PortType.CONSOLE, "/dev/lab/adapter", serial_device_id=dev.id
        )
        with pytest.raises(ValueError):
            manager.delete_serial_device(dev.id)
        port = manager.get_serial_port(sbc.id, PortType.CONSOLE)
        assert port is not None and port.serial_device_id == dev.id

    def test_deleting_an_assigned_sdwire_device_is_refused(self, manager):
        """No silent cascade: the board keeps its SDWire assignment."""
        sw = manager.create_sdwire_device(name="sw", serial_number="sn")
        manager.assign_sdwire(manager.get_sbc_by_name("pi-1").id, sw.id)
        with pytest.raises(ValueError):
            manager.delete_sdwire_device(sw.id)
        assert manager.get_sbc_by_name("pi-1").sdwire.id == sw.id


# ---------------------------------------------------------------------------
# get_custody arguments, since, the caller's current claim
# ---------------------------------------------------------------------------


class TestGetCustodyArguments:
    @pytest.mark.parametrize(
        "since", ["0001-01-01T00:00:00+05:00", "9999-12-31T23:59:59.999999-05:00"]
    )
    def test_since_out_of_range_in_utc_is_invalid(self, manager, since):
        """Year 1 east of UTC, or 9999 west of it, has no UTC time: it is
        not a since (ValueError), not an OverflowError."""
        with pytest.raises(ValueError, match="out of range"):
            _custody(manager, "me", since=since, full=True)

    @pytest.mark.parametrize(
        "since", ["0001-01-01T00:00:00Z", "9999-12-31T23:59:59.999999Z"]
    )
    def test_since_at_the_ends_of_time(self, manager, clock, since):
        """The earliest and latest times there are still work: everything
        on record is after the first, nothing after the last."""
        _claim(manager, custody="other")
        _release(manager)
        block = _custody(manager, "me", since=since, full=True)
        holders = [h["custody_id"] for h in block["holders_since"]]
        assert holders == (["other"] if since.startswith("0001") else [])

    def test_unknown_board(self, manager):
        with pytest.raises(UnknownSBCError):
            manager.get_custody("nope", "me")

    @pytest.mark.parametrize("value", ["", "  ", "\u00a0", None, 5])
    def test_invalid_custody_id(self, manager, value):
        with pytest.raises(InvalidCustodyIdError):
            manager.get_custody("pi-1", value)

    def test_long_custody_id_is_a_valid_key(self, manager):
        """A lookup key: no length cap (a derived id may be long)."""
        block = manager.get_custody("pi-1", "x" * 500)
        assert block["baseline"] is None

    @pytest.mark.parametrize("since", ["yesterday", "", "2026-13-01", 12])
    def test_unparseable_since(self, manager, since):
        with pytest.raises(ValueError):
            manager.get_custody("pi-1", "me", since=since)

    def test_since_mode(self, manager, clock):
        _claim(manager, session=MCP_B, custody="bob")
        clock.advance(10)
        _release(manager, session=MCP_B)
        clock.advance(10)
        cut = timeutil.now()
        clock.advance(10)
        _act(manager, "pi-1", "cli:john", "power_cycle")
        for since in (cut, timeutil.iso(cut), cut.astimezone().isoformat()):
            block = manager.get_custody("pi-1", "me", since=since, full=True)
            assert block["baseline"] == timeutil.iso(cut)
            assert block["history_complete"] is True
            assert block["holders_since"] == []
            assert block["actions_since"] == [
                {"actor": "cli:john", "counts": {"power_cycle": 1}}
            ]
        # Naive text is UTC.
        naive = timeutil.to_db(cut)
        assert manager.get_custody("pi-1", "me", since=naive)["baseline"] == (
            timeutil.iso(cut)
        )
        early = manager.get_custody(
            "pi-1", "me", since=cut - timedelta(seconds=30), full=True
        )
        assert [h["custody_id"] for h in early["holders_since"]] == ["bob"]

    def test_since_overrides_own_baseline(self, manager, clock):
        _claim(manager, custody="me")
        clock.advance(10)
        _release(manager)
        clock.advance(10)
        _act(manager, "pi-1", "cli:john", "power_cycle")
        cut = timeutil.now() + timedelta(seconds=1)
        assert _custody(manager, "me", since=cut)["activity_since_your_release"] is (
            False
        )

    def test_while_the_caller_holds_the_board(self, manager, clock):
        _claim(manager, custody="me")
        clock.advance(10)
        released = _release(manager)
        clock.advance(10)
        _claim(manager, custody="me")
        clock.advance(10)
        _act(manager, "pi-1", MCP_A, "power_cycle")
        block = _custody(manager, "me")
        assert block == {
            "activity_since_your_release": False,
            "baseline": timeutil.iso(released.released_at),
            "history_complete": True,
        }

    def test_works_without_claims(self, manager, clock):
        _act(manager, "pi-1", "cli:john", "power_cycle")
        block = _custody(manager, "cli:john", full=True)
        assert block["baseline"] is None
        assert block["actions_since"] == [
            {"actor": "cli:john", "counts": {"power_cycle": 1}}
        ]

    def test_full_mode_keys(self, manager, clock):
        _claim(manager, custody="me")
        clock.advance(1)
        _release(manager)
        block = _custody(manager, "me", full=True)
        assert list(block) == [
            "activity_since_your_release",
            "baseline",
            "history_complete",
            "holders_since",
            "actions_since",
            "actions_by_period",
            "last_fingerprint",
        ]

    def test_since_with_offset_and_inside_holders_claim(self, manager, clock):
        _claim(manager, session=MCP_B, custody="bob")
        clock.advance(100)
        mid = timeutil.now() - timedelta(seconds=50)
        clock.advance(10)
        manager.release_claim("pi-1", MCP_B)
        since = mid.astimezone(timezone(timedelta(hours=2))).isoformat()
        blk = manager.get_custody("pi-1", "me", since=since)
        assert [h["custody_id"] for h in blk["holders_since"]] == ["bob"]
        assert blk["baseline"] == timeutil.iso(mid)

    def test_since_future_is_no_activity(self, manager, clock):
        _act(manager, "pi-1", "cli:eve", "power_on")
        blk = manager.get_custody(
            "pi-1", "me", since=timeutil.now() + timedelta(days=1)
        )
        assert blk["activity_since_your_release"] is False

    def test_since_now_is_unchanged(self, manager, clock):
        _act(manager, "pi-1", "cli:john", "power_on")
        clock.advance(1)
        block = _custody(manager, "anyone", since=timeutil.iso(timeutil.now()))
        assert block["activity_since_your_release"] is False

    def test_since_naive_is_utc(self, manager, clock):
        t = timeutil.now()
        clock.advance(5)
        _act(manager, "pi-1", "cli:j", "power_on")
        full = _custody(manager, "x", since=t.replace(tzinfo=None), full=True)
        assert full["actions_since"] == [{"actor": "cli:j", "counts": {"power_on": 1}}]

    def test_no_claims_actions_only(self, manager, clock):
        t0 = timeutil.now()
        clock.advance(5)
        _act(manager, "pi-1", "cli:eve", "sdwire_to_dut")
        blk = manager.get_custody("pi-1", "cli:eve", since=t0)
        assert blk["holders_since"] == []
        assert blk["actions_since"][0]["counts"] == {"sdwire_to_dut": 1}
        assert manager.get_custody("pi-1", "cli:eve")["history_complete"] is False

    @pytest.mark.parametrize("value", ["a\x00b", "a\u200bb"])
    def test_refused_characters_in_a_lookup_are_escaped(self, manager, value):
        """A lookup is normalized as a derived id is, so it never fails on
        a character a derived id may hold."""
        assert manager.get_custody("pi-1", value)["baseline"] is None


# ---------------------------------------------------------------------------
# Size: compact under ~1.5 KB, unchanged under 200 characters, full untruncated
# ---------------------------------------------------------------------------


class TestCompactSize:
    LONG = "😀" * 400

    def _worst(self, m, clock, n_holders=7, n_actors=12, text=None):
        text = text or self.LONG
        # 32 keys, as close to 2048 bytes as these sizes go.
        fp = {f"{'😀' * 4}{i:02d}": "😀" * 9 + "abc" for i in range(32)}
        assert ReleaseStatement(fingerprint=fp)  # within the limits
        _claim(m, custody="me")
        clock.advance(1)
        _release(m)
        clock.advance(1)
        for i in range(n_holders):
            cid = f"{i}" + "😀" * 127
            _claim(
                m,
                session=MCP_B,
                custody=cid,
                agent=text,
                reason=text,
            )
            clock.advance(1)
            _release(
                m,
                session=MCP_B,
                summary=("😀" * 512),
                functional_state=("😀" * 256),
                functional="no",
                fingerprint=fp,
            )
            clock.advance(1)
        labels = [a for a, e in CUSTODY_ACTIONS if e == "sbc"]
        for i in range(n_actors):
            actor = f"cli:{i:02d}" + "😀" * 100
            for action in labels:
                _act(m, "pi-1", actor, action)
        return fp

    def test_worst_case_fits(self, manager, clock):
        self._worst(manager, clock)
        block = _custody(manager, "me")
        assert _size(block) <= CUSTODY_COMPACT_MAX_BYTES
        assert block["holders_more"].endswith("more: get_custody")
        assert block["actions_more"].endswith("more: get_custody")
        assert list(block) == [
            "activity_since_your_release",
            "baseline",
            "history_complete",
            "warning",
            "holders_since",
            "holders_more",
            "actions_since",
            "actions_more",
            "last_fingerprint",
        ]
        assert block["holders_since"] and block["actions_since"]

    @pytest.mark.parametrize("n_holders, n_actors", [(1, 1), (2, 0), (0, 3), (6, 1)])
    def test_other_worst_shapes_fit(self, manager, clock, n_holders, n_actors):
        self._worst(manager, clock, n_holders=n_holders, n_actors=n_actors)
        assert _size(_custody(manager, "me")) <= CUSTODY_COMPACT_MAX_BYTES

    def test_ascii_worst_case_fits(self, manager, clock):
        self._worst(manager, clock, text="a" * 2000)
        assert _size(_custody(manager, "me")) <= CUSTODY_COMPACT_MAX_BYTES

    def test_long_via_board_names_fit(self, manager, clock):
        names = ["😀" * 300 + str(i) for i in range(3)]
        for name in ["pi-1", *names]:
            sbc = manager.get_sbc_by_name(name) or manager.create_sbc(name=name)
            manager.assign_power_plug(sbc.id, PlugType.TASMOTA, "10.0.0.7")
        self._worst(manager, clock, n_holders=1, n_actors=0)
        for i, name in enumerate(names):
            _act(manager, name, f"cli:{i}" + "😀" * 120, "power_on")
            _act(manager, name, f"cli:{i}" + "😀" * 120, "sdwire_update")
        block = _custody(manager, "me")
        assert _size(block) <= CUSTODY_COMPACT_MAX_BYTES
        assert "via" in block["actions_since"][0]

    def test_texts_truncated_in_compact(self, manager, clock):
        _claim(manager, custody="me")
        clock.advance(1)
        _release(manager)
        clock.advance(1)
        _claim(manager, session=MCP_B, custody="bob", reason="r" * 100)
        _release(manager, session=MCP_B, summary="s" * 300, functional_state="f" * 200)
        (holder,) = _custody(manager, "me")["holders_since"]
        # Caps are bytes of JSON; the "…" counts 6 (\u2026).
        assert holder["statement"]["summary"] == "s" * 194 + "…"
        assert holder["statement"]["functional_state"] == "f" * 114 + "…"
        assert holder["reason"] == "r" * 74 + "…"
        assert holder["custody_id"] == "bob"

    def test_long_agent_name_capped_in_compact_warning(self, manager, clock):
        _claim(manager, custody="me")
        clock.advance(1)
        _release(manager)
        clock.advance(1)
        _claim(manager, session=MCP_B, custody="bob", agent="a" * 500, seconds=60)
        clock.advance(200)
        manager.expire_stale_claims(grace_seconds=60)
        compact = _custody(manager, "me")
        assert compact["activity_since_your_release"] is True
        assert ("last holder " + "a" * 18 + "… ended") in compact["warning"]
        assert ("a" * 500) in _custody(manager, "me", full=True)["warning"]

    def test_five_holders_at_most(self, manager, clock):
        _claim(manager, custody="me")
        clock.advance(1)
        _release(manager)
        for i in range(8):
            clock.advance(1)
            _claim(manager, session=MCP_B, custody=f"h{i}")
            _release(manager, session=MCP_B)
        block = _custody(manager, "me")
        assert [h["custody_id"] for h in block["holders_since"]] == [
            "h7",
            "h6",
            "h5",
            "h4",
            "h3",
        ]
        assert block["holders_more"] == "+3 more: get_custody"

    def test_full_mode_has_everything_untruncated(self, manager, clock):
        fp = self._worst(manager, clock)
        block = _custody(manager, "me", full=True)
        assert len(block["holders_since"]) == 7
        assert len(block["actions_since"]) == 12
        assert "holders_more" not in block and "actions_more" not in block
        holder = block["holders_since"][0]
        assert holder["statement"]["summary"] == "😀" * 512
        assert holder["statement"]["functional_state"] == "😀" * 256
        assert holder["agent_name"] == self.LONG
        assert holder["reason"] == self.LONG
        assert "observed" in holder
        assert block["last_fingerprint"] == fp
        assert _size(block) > CUSTODY_COMPACT_MAX_BYTES

    def test_compact_many_actors_only(self, manager, clock):
        _claim(manager, custody="me")
        clock.advance(1)
        _release(manager)
        clock.advance(1)
        for i in range(300):
            _act(manager, "pi-1", f"cli:{i:03d}" + "😀" * 120, "power_on")
        block = _custody(manager, "me")
        assert _size(block) <= CUSTODY_COMPACT_MAX_BYTES
        assert block["actions_more"].startswith("+")
        assert len(json.dumps(block, ensure_ascii=False).encode()) <= 1600

    def test_random_texts_fit(self, manager, clock):
        import random

        rng = random.Random(7)
        alphabet = 'aé中😀"\\\n'

        def text(n):
            return "".join(rng.choice(alphabet) for _ in range(n))

        _claim(manager, custody="me")
        _release(manager)
        for i in range(12):
            session = f"mcp-stdio:{500 + i}-1"
            _claim(
                manager,
                session=session,
                custody=text(60).replace("\n", "x") or "z",
                agent=text(rng.randint(1, 300)),
                reason=text(rng.randint(0, 900)),
            )
            if i % 3:
                _release(
                    manager,
                    session=session,
                    summary=text(400) or None,
                    functional="no",
                    functional_state=text(200) or None,
                )
            else:
                manager.force_release_claim("pi-1", "test", "x")
            clock.advance(1)
            assert _size(_custody(manager, "me")) <= CUSTODY_COMPACT_MAX_BYTES


class TestCompactFuzz:
    ALPHABET = 'a\u00e9\u20ac\U0001f600\u0301\u4e00"\\</>x '

    def _text(self, rng, n):
        return "".join(rng.choice(self.ALPHABET) for _ in range(n))

    def test_random_histories_stay_within_the_caps(self, tmp_path):
        """Seeded random histories (long multi-byte names, statements,
        force releases, outside-claim actions): the compact block stays
        within its bound, and the unchanged block stays short."""
        import random

        from labctl.core.custody import compact_size

        rng = random.Random(85)
        m = ResourceManager(get_database(tmp_path / "f.db"))
        m.create_sbc(name="pi")
        for round_ in range(25):
            for i in range(rng.randint(0, 8)):
                session = f"s{round_}-{i}"
                m.claim_sbc(
                    sbc_name="pi",
                    agent_name=self._text(rng, rng.randint(1, 300)),
                    session_id=session,
                    session_kind="mcp-stdio",
                    duration_seconds=600,
                    reason=self._text(rng, rng.randint(1, 500)),
                    custody_id=self._text(rng, 128).strip() or "z",
                )
                if rng.choice(["release", "force", "release"]) == "force":
                    m.force_release_claim("pi", "x")
                    continue
                fingerprint = {
                    self._text(rng, 3).strip() or f"k{j}": self._text(rng, 10)
                    for j in range(rng.randint(0, 32))
                }
                try:
                    statement = ReleaseStatement(
                        summary=self._text(rng, 400),
                        functional_state=self._text(rng, 200),
                        functional=rng.choice(["yes", "no", "unknown"]),
                        fingerprint=fingerprint or None,
                    )
                except InvalidReleaseStatementError:
                    statement = ReleaseStatement(
                        functional="no", functional_state=self._text(rng, 200)
                    )
                m.release_claim("pi", session, statement=statement)
            sbc = m.get_sbc_by_name("pi")
            for i in range(rng.randint(0, 12)):
                actor = f"cli:{self._text(rng, rng.randint(1, 80))}"
                with audit.activity_context(actor, "cli"):
                    m.update_sbc(sbc.id, description=str(i))
                    audit.emit(
                        m.db,
                        action=rng.choice(
                            ["power_on", "power_off", "flash_image", "serial_send"]
                        ),
                        entity_type="sbc",
                        entity_id=sbc.id,
                        entity_name="pi",
                    )
            for custody_id in ("nobody", "z"):
                block = m.get_custody("pi", custody_id)
                size = compact_size(block)
                assert size <= CUSTODY_COMPACT_MAX_BYTES, (size, block)
                if not block["activity_since_your_release"]:
                    assert len(json.dumps(block)) < 200, block


class TestCompactWorstCase:
    """COMPACT_CAPS and UNCHANGED_CAPS are fixed: the worst case fits by
    construction. The arithmetic is in the comment on COMPACT_CAPS; these
    tests measure each part again."""

    T = timeutil.from_db("2026-12-06 12:00:00.123456")
    # ASCII fills every cap exactly: the worst case. A four-byte character
    # is 12 bytes escaped, a quote or backslash 2, a control character 6:
    # caps can't be overrun either way.
    FILLS = ["a", "😀", '"', "\\", "\x01"]
    # Relay purposes that differ only at the end, as real ones do.
    PURPOSES = ["usb_power_break_hub", "usb_power_break_dut"] + [
        f"usb_power_break_{j}" for j in range(7)
    ]
    # The comment on COMPACT_CAPS, part by part (bytes of "key":value).
    BUDGET = {
        "head": 98,
        "warning": 120,
        "holders_since": 891,
        "changes as their count": 14,
        "holders_more + actions_more": 92,
        "actions_since": 268,
        "last_fingerprint": 41,
        "braces and commas": 10,
    }

    def _claim(self, fill="a", **kw):
        big = fill * 300
        relays = [
            {"purpose": p, "actuator": big, "channel": 1, "state": big}
            for p in self.PURPOSES
        ]
        fields = dict(
            id=7,
            agent_name=big,
            custody_id=big,
            reason=big,
            acquired_at=self.T,
            expires_at=self.T,
            released_at=self.T,
            release_reason=ReleaseReason.RELEASED,
            release_summary=big,
            release_functional_state=big,
            release_functional="no",
            release_fingerprint={str(i): "x" for i in range(32)},
            release_observed={
                "power": {"state": big, "at": big, "source": big},
                "relays": relays,
                "sdwire": {"device": big, "position": big, "at": big},
                "image_flashed": {"image": big, "sha256": big, "at": big},
            },
        )
        fields.update(kw)
        return Claim(**fields)

    def _action(self, fill="a", digits=10):
        labels = sorted(set(CUSTODY_ACTIONS.values()), key=len, reverse=True)
        top = 10**digits - 1
        counts = {label: top - i for i, label in enumerate(labels)}
        # via_relay: the longest of VIA_KEYS.
        return {"actor": fill * 300, "counts": counts, "via_relay": fill * 300}

    def _changes(self, holders, fill="a"):
        """Each holder's declared changes (#86): the most a claim may
        have, every text far over its cap, a revert hint on each."""
        return {
            c.id: [
                CustodyChange(
                    id=n,
                    claim_id=c.id,
                    category="firmware",
                    description=fill * 1024,
                    revert_hint=fill * 1024,
                    recorded_at=self.T,
                )
                for n in range(CHANGES_MAX_PER_CLAIM)
            ]
            for c in holders
        }

    def _head(self):
        return {
            "activity_since_your_release": True,
            "baseline": timeutil.iso(self.T),
            "history_complete": False,
        }

    @staticmethod
    def _kv(key, value):
        return _size({key: value}) - 2

    def test_parts_fit_the_budget(self):
        """Each part of the worst case, measured, is within its line of
        the comment on COMPACT_CAPS, and the lines add up to at most
        CUSTODY_COMPACT_MAX_BYTES."""
        claim = self._claim()
        block = compact_block(
            self._head(),
            claim,
            {7: self.T},
            [claim] * 9,
            [self._action()] * 3,
            claim.release_fingerprint,
            changes=self._changes([claim]),
        )
        holder = block["holders_since"][0]
        holder["observed"]["relays_more"] = 10**10 - 1  # ten digits
        assert holder["changes"] == CHANGES_MAX_PER_CLAIM
        changes_part = _size(holder) - _size(
            {k: v for k, v in holder.items() if k != "changes"}
        )
        more = "+9999999999 more: get_custody"
        measured = {
            "head": sum(self._kv(k, v) for k, v in self._head().items()),
            "warning": self._kv("warning", block["warning"]),
            "holders_since": self._kv("holders_since", [holder]) - changes_part,
            # Its key, the count and the comma before it.
            "changes as their count": changes_part,
            "holders_more + actions_more": 2 * self._kv("holders_more", more),
            "actions_since": self._kv("actions_since", block["actions_since"]),
            "last_fingerprint": self._kv("last_fingerprint", block["last_fingerprint"]),
            "braces and commas": _size(block)
            - sum(self._kv(k, v) for k, v in block.items()),
        }
        over = {
            k: (v, self.BUDGET[k]) for k, v in measured.items() if v > self.BUDGET[k]
        }
        assert not over, (
            f"(measured, budget) over budget: {over}. A cap changed: redo the "
            "arithmetic in the comment on COMPACT_CAPS and BUDGET here."
        )
        assert sum(self.BUDGET.values()) <= CUSTODY_COMPACT_MAX_BYTES, (
            f"the budget adds up to {sum(self.BUDGET.values())}, over "
            f"{CUSTODY_COMPACT_MAX_BYTES}: lower a cap in COMPACT_CAPS"
        )

    @pytest.mark.parametrize("declared", [False, True])
    @pytest.mark.parametrize("digits", [10, 13])
    @pytest.mark.parametrize("fill", FILLS)
    def test_compact_worst_case_fits(self, fill, digits, declared):
        claim = self._claim(fill)
        block = compact_block(
            self._head(),
            claim,
            {7: self.T},
            [claim] * 9,
            [self._action(fill, digits)] * 3,
            claim.release_fingerprint,
            changes=self._changes([claim], fill) if declared else None,
        )
        assert _size(block) <= CUSTODY_COMPACT_MAX_BYTES
        # Declared changes (#86): their count, the holder kept.
        if declared:
            assert block["holders_since"][0]["changes"] == CHANGES_MAX_PER_CLAIM
        else:
            assert "changes" not in block["holders_since"][0]
        # Every step ran: one holder (with observed), one actor, the
        # fingerprint as its key count.
        assert len(block["holders_since"]) == 1
        assert block["holders_more"] == "+8 more: get_custody"
        assert len(block["actions_since"]) == 1
        assert block["actions_more"] == "+2 more: get_custody"
        assert len(block["actions_since"][0]["counts"]) == 5  # 4 + other
        assert block["last_fingerprint"] == "32 keys: get_custody"
        observed = block["holders_since"][0]["observed"]
        assert observed["relays_more"] == 7
        # The two purposes stay apart: cut in the middle, the tail kept.
        (hub, _), (dut, _) = observed["relays"]
        assert hub != dut and hub.endswith("_hub") and dut.endswith("_dut")

    @pytest.mark.parametrize("yours", [True, False])
    @pytest.mark.parametrize(
        "how", ["released", "expired", "force-released", "session-lost"]
    )
    @pytest.mark.parametrize("fill", FILLS)
    def test_unchanged_worst_case_fits(self, yours, how, fill):
        statement = how == "released"
        claim = self._claim(
            fill,
            release_reason=ReleaseReason(how),
            release_summary="s" if statement else None,
            release_functional_state=fill * 300 if statement else None,
            release_functional="no" if statement else None,
        )
        head = {
            "activity_since_your_release": False,
            "baseline": timeutil.iso(self.T),
            "history_complete": True,
        }
        block = unchanged_block(head, claim, self.T, yours)
        assert "warning" in block
        assert len(json.dumps(block)) < CUSTODY_UNCHANGED_MAX_CHARS, block

    def test_truncate_counts_json_bytes(self):
        assert truncate("a" * 10, 10) == "a" * 10
        assert truncate("a" * 11, 10) == "aaaa…"  # "…" is 6 bytes escaped
        assert truncate("😀" * 3, 12) == "…"  # 12 bytes each
        assert truncate("é" * 3, 18) == "é" * 3
        assert truncate('"' * 9, 10) == '""…'  # each \\" is 2
        assert truncate("abc", 3) == "abc" and truncate("abcd", 3) == ""
        assert truncate(None, 5) is None and truncate("x" * 99, None) == "x" * 99

    def test_truncate_in_the_middle(self):
        text = "mcp-http:123456-1765000000:alice#" + "0" * 31 + "7"
        cut = truncate(text, 34, 16)
        assert cut == "mcp-http:123…" + "0" * 15 + "7"
        assert len(json.dumps(cut)) - 2 == 34
        assert truncate("a" * 40, 10, 16) == "…aaaa"  # the tail fits the budget
        assert truncate("short", 34, 16) == "short"

    def _holder_with_long_purposes(self, i, fill):
        big = fill * 400
        relays = [{"purpose": f"{fill * 20}{j}", "state": big} for j in range(5)]
        return Claim(
            id=i,
            sbc_id=1,
            agent_name=big,
            session_id=big,
            session_kind="cli",
            reason=big,
            acquired_at=self.T,
            duration_seconds=1,
            expires_at=self.T,
            released_at=self.T,
            release_reason=ReleaseReason.RELEASED,
            release_summary=big,
            release_functional_state=big,
            release_functional="no",
            custody_id=big,
            release_fingerprint={str(k) * 30: "y" * 30 for k in range(32)},
            release_observed={
                "power": {"state": big},
                "sdwire": {"position": big},
                "image_flashed": {"image": big},
                "relays": relays,
            },
        )

    @pytest.mark.parametrize("fill", ["a", "😀", '"', "\\", "\u0001"])
    def test_distinct_relay_purposes_worst_case(self, fill):
        holders = [self._holder_with_long_purposes(i, fill) for i in range(40, 0, -1)]
        labels = sorted(set(CUSTODY_ACTIONS.values()), key=len, reverse=True)
        counts = {lab: 10**12 + i for i, lab in enumerate(labels)}
        actions = [
            {"actor": fill * 500, "counts": counts, "via": fill * 500}
            for _ in range(30)
        ]
        head = {
            "activity_since_your_release": True,
            "baseline": timeutil.iso(self.T),
            "history_complete": False,
        }
        ends = {c.id: self.T for c in holders}
        for changes in (None, self._changes(holders, fill)):
            blk = compact_block(
                head,
                holders[0],
                ends,
                holders,
                actions,
                holders[0].release_fingerprint,
                changes=changes,
            )
            size = len(json.dumps(blk, separators=(",", ":")).encode())
            assert size <= CUSTODY_COMPACT_MAX_BYTES, (size, blk)
            assert len(blk["holders_since"][0]["observed"]["relays"]) == 2


class TestCompactIdsStayDistinct:
    """Compact cuts a custody id or actor in the middle: the tail tells
    them apart (the MCP connection, the user)."""

    BASE = "mcp-http:123456-1765000000:alice"

    def test_default_ids_differing_in_the_tail(self, manager, clock):
        ids = [f"{self.BASE}#{'0' * 31}{i}" for i in range(3)]
        _claim(manager, default="me-id")
        manager.release_claim("pi-1", MCP_A)
        for i, cid in enumerate(ids):
            clock.advance(5)
            s = f"mcp-stdio:{i + 2}-1"
            _claim(manager, session=s, default=cid, agent="claude")
            manager.release_claim("pi-1", s)
        blk = manager.get_custody("pi-1", "me-id")
        shown = [h["custody_id"] for h in blk["holders_since"]]
        assert len(set(shown)) == 3, shown
        assert [c[-1] for c in shown] == ["2", "1", "0"]

    def test_actors_differing_in_the_user(self, manager, clock):
        _claim(manager, custody="me")
        manager.release_claim("pi-1", MCP_A)
        clock.advance(5)
        users = ["team-lab-automation-bot-1", "team-lab-automation-bot-2"]
        for user in users:
            _act(manager, "pi-1", f"mcp-http:123456-1765000000:{user}", "power_on")
        actors = [
            a["actor"] for a in manager.get_custody("pi-1", "me")["actions_since"]
        ]
        assert len(set(actors)) == 2
        assert [a[-5:] for a in actors] == ["bot-1", "bot-2"]


class TestUnchangedBlockSize:
    """#84 §3: with no activity the compact block stays under ~200
    characters, warning included, whatever the texts."""

    def _assert_short(self, block):
        assert block["activity_since_your_release"] is False
        assert len(json.dumps(block)) < CUSTODY_UNCHANGED_MAX_CHARS, block

    def test_own_non_functional_release_max_lengths(self, manager, clock):
        _claim(manager, custody="me", agent="a" * 128)
        clock.advance(5)
        _release(manager, functional="no", functional_state="x" * 1024)
        clock.advance(5)
        block = _custody(manager, "me")
        self._assert_short(block)
        assert block["warning"].startswith("you released it as not functional: xx")

    def test_own_non_functional_release_multibyte_state(self, manager, clock):
        _claim(manager, custody="me", agent="😀" * 128)
        clock.advance(5)
        _release(manager, functional="no", functional_state="😀" * 256)
        clock.advance(5)
        block = _custody(manager, "me")
        self._assert_short(block)
        assert block["warning"].startswith("you released it as not functional")

    @pytest.mark.parametrize("how", ["expired", "force-released", "session-lost"])
    def test_own_end_without_statement(self, manager, clock, how):
        session = "mcp-stdio:999999999-1" if how == "session-lost" else MCP_A
        _claim(manager, session=session, custody="me", agent="a" * 128, seconds=60)
        if how == "force-released":
            manager.force_release_claim("pi-1", "x" * 500, released_by="b" * 200)
        else:
            clock.advance(500)
            if how == "expired":
                manager.expire_stale_claims(grace_seconds=60)
            else:
                assert manager.release_dead_sessions(grace_seconds=60) == 1
        block = _custody(manager, "me")
        self._assert_short(block)
        assert block["warning"] == (
            f"your last claim ended without a statement ({how}); state unknown"
        )

    def test_full_mode_keeps_the_long_text(self, manager, clock):
        _claim(manager, custody="me", agent="a" * 128)
        clock.advance(5)
        _release(manager, functional="no", functional_state="x" * 1024)
        warning = _custody(manager, "me", full=True)["warning"]
        assert warning == "you released it as not functional: " + "x" * 114 + "…"

    def test_someone_elses_claim_at_the_baseline_fits(self):
        """A tie at the baseline can leave another holder's claim as the
        board's last ended one: not named, so the block fits."""

        claim = Claim(
            id=1,
            agent_name="😀" * 128,
            release_reason=None,
            released_at=timeutil.now(),
            expires_at=timeutil.now(),
        )
        head = {
            "activity_since_your_release": False,
            "baseline": timeutil.iso(timeutil.now()),
            "history_complete": True,
        }
        block = unchanged_block(head, claim, timeutil.now(), yours=False)
        assert len(json.dumps(block)) < CUSTODY_UNCHANGED_MAX_CHARS
        assert block["warning"] == (
            "last holder ended without a statement (expired); state unknown"
        )

    def test_unchanged_since_mode_someone_elses_nonfunctional(self, manager, clock):
        _claim(manager, session=MCP_B, agent="😀" * 128, custody="bob")
        clock.advance(1)
        _release(manager, session=MCP_B, functional="no", functional_state="😀" * 256)
        clock.advance(1)
        block = _custody(manager, "me", since=timeutil.now())
        assert block["activity_since_your_release"] is False
        assert len(json.dumps(block)) < CUSTODY_UNCHANGED_MAX_CHARS, block
        assert block["warning"].startswith("last holder released it as not")


# ---------------------------------------------------------------------------
# The allowlist covers every action the code records
# ---------------------------------------------------------------------------


class TestCustodyAllowlist:
    """Every (action, entity_type) recorded anywhere in src/labctl is
    either counted (CUSTODY_ACTIONS) or deliberately not
    (CUSTODY_IGNORED_ACTIONS), so a new action can't be missed silently.

    Found by an AST scan of the calls that record activity. Each recording
    function is listed with where its action and entity type come from; a
    call whose action isn't a literal must be inside a recording function
    of this table that takes it as an argument (whose own callers are then
    checked), or the test fails and the new wrapper has to be added here.
    """

    # name -> (action: arg index or keyword or ("fixed", value),
    #          entity_type: arg index or keyword or ("fixed", value))
    RECORDERS = {
        "emit": ("action", "entity_type"),  # audit.emit (keywords)
        "_audit_log": (0, 1),
        "_audit_removal": (("fixed", "remove"), 0),
        "_audit_actuator_event": (1, ("fixed", "binding")),
        "_run_on_outlet": (2, ("fixed", "sbc")),
        "_recovery": (5, ("fixed", "sbc")),
        # The echoes on boards sharing the hardware (#57).
        "record_on_sharers": (2, ("fixed", "sbc")),
        # audit.Target.record / .run / .run_shared and sdwire's _run record
        # on a board (entity "sbc", or the Target's literal entity type).
        "record": (0, "target"),
        "run": (0, "target"),
        "run_shared": (0, "target"),
        "_run": (0, "target"),
    }
    # _run is SDWireController's; other classes have unrelated _run methods.
    RUN_FILES = {"sdwire/controller.py"}

    def _arg(self, call, spec):
        if isinstance(spec, tuple):
            return ast.Constant(spec[1])
        if isinstance(spec, int):
            return call.args[spec] if len(call.args) > spec else None
        for kw in call.keywords:
            if kw.arg == spec:
                return kw.value
        return None

    @staticmethod
    def _is_target(func) -> bool:
        recv = func.value
        if isinstance(recv, ast.Call):
            recv = recv.func
        name = getattr(recv, "id", None) or getattr(recv, "attr", None) or ""
        return "target" in name.lower()

    def _scan(self):
        found = set()
        problems = []
        for path in sorted(SRC.rglob("*.py")):
            rel = path.relative_to(SRC).as_posix()
            if rel == "core/audit.py":  # the mechanism itself
                continue
            tree = ast.parse(path.read_text())
            target_types = {"sbc"}
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Call)
                    and getattr(node.func, "id", getattr(node.func, "attr", None))
                    == "Target"
                    and len(node.args) >= 3
                    and isinstance(node.args[2], ast.Constant)
                ):
                    target_types.add(node.args[2].value)
            self._walk(tree, rel, [], target_types, found, problems)
        return found, problems

    def _walk(self, node, rel, stack, target_types, found, problems):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            stack = stack + [node]
        if isinstance(node, ast.Call):
            self._check_call(node, rel, stack, target_types, found, problems)
        for child in ast.iter_child_nodes(node):
            self._walk(child, rel, stack, target_types, found, problems)

    @staticmethod
    def _is_echoed_verb(expr) -> bool:
        return (
            isinstance(expr, ast.Subscript)
            and getattr(expr.value, "id", None) == "_ECHOED_VERBS"
        )

    def _params(self, fn):
        a = fn.args
        return {x.arg for x in a.posonlyargs + a.args + a.kwonlyargs}

    def _forwarded(self, expr, stack) -> bool:
        """A non-literal value that is a parameter of an enclosing
        recording function (``a or b`` of such parameters too)."""
        names = [v for v in expr.values] if isinstance(expr, ast.BoolOp) else [expr]
        for n in names:
            if not isinstance(n, ast.Name):
                return False
            if not any(
                fn.name in self.RECORDERS and n.id in self._params(fn) for fn in stack
            ):
                return False
        return True

    def _check_call(self, call, rel, stack, target_types, found, problems):
        func = call.func
        name = getattr(func, "id", None) or getattr(func, "attr", None)
        if name not in self.RECORDERS:
            return
        if name == "emit" and not any(k.arg == "action" for k in call.keywords):
            return  # socket.io's emit, not the activity log's
        if name in ("record", "run", "run_shared") and not (
            isinstance(func, ast.Attribute) and self._is_target(func)
        ):
            return
        if name == "_run" and rel not in self.RUN_FILES:
            return
        action_spec, entity_spec = self.RECORDERS[name]
        actions = [self._arg(call, action_spec)]
        if name in ("_run_on_outlet", "run_shared"):
            actions.append(self._arg(call, "sharer_action"))
        if self._is_echoed_verb(actions[0]):
            # A relay verb's echo: each of runtime._ECHOED_VERBS.
            actions = [ast.Constant(v) for v in sorted(set(_ECHOED_VERBS.values()))]
        if entity_spec == "target":
            entities = [ast.Constant(t) for t in sorted(target_types)]
        else:
            entities = [self._arg(call, entity_spec) or ast.Constant("")]
        where = f"{rel}:{call.lineno}"
        for action in actions:
            if action is None:
                continue
            if isinstance(action, ast.Constant) and action.value is None:
                continue
            for entity in entities:
                a_lit = isinstance(action, ast.Constant)
                e_lit = isinstance(entity, ast.Constant)
                if (not a_lit and not self._forwarded(action, stack)) or (
                    not e_lit and not self._forwarded(entity, stack)
                ):
                    problems.append(f"{where}: {name}() with a computed argument")
                    continue
                if a_lit and e_lit:
                    found.add((action.value, entity.value))

    def test_every_recorded_action_is_classified(self):
        found, problems = self._scan()
        assert not problems, problems
        known = set(CUSTODY_ACTIONS) | set(CUSTODY_IGNORED_ACTIONS)
        missing = sorted(found - known)
        assert not missing, f"classify in CUSTODY_ACTIONS or IGNORED: {missing}"

    def test_classification_names_real_actions(self):
        found, _ = self._scan()
        stale = sorted((set(CUSTODY_ACTIONS) | set(CUSTODY_IGNORED_ACTIONS)) - found)
        assert not stale, f"not recorded anywhere (typo?): {stale}"

    def test_no_action_is_both(self):
        assert not set(CUSTODY_ACTIONS) & set(CUSTODY_IGNORED_ACTIONS)

    def test_scan_finds_the_known_recorders(self):
        found, _ = self._scan()
        for pair in [
            ("power_cycle", "sbc"),
            ("sdwire_to_host", "sbc"),
            ("serial_send", "serial_port"),
            ("press", "binding"),
            ("actuator_set", "actuator_channel"),
            ("remove", "power_plug"),
            ("enter_recovery", "sbc"),
        ]:
            assert pair in found
        assert len(found) >= 45

    def test_counted_rows_drive_activity(self, manager, clock):
        """The allowlist is what get_custody reads: an action in it counts,
        one outside it doesn't (not a tautology about the constant)."""
        _claim(manager, custody="me")
        clock.advance(1)
        _release(manager)
        clock.advance(1)
        _act(manager, "pi-1", "cli:john", "image_upload")
        assert _custody(manager, "me", full=True)["actions_since"] == []
        _act(manager, "pi-1", "cli:john", "boot_test")
        assert _custody(manager, "me", full=True)["actions_since"] == [
            {"actor": "cli:john", "counts": {"boot_test": 1}}
        ]

    def test_every_hardware_action_says_what_it_uses(self, manager):
        hardware = {
            label
            for pair, label in CUSTODY_ACTIONS.items()
            if pair not in CUSTODY_CONFIG_ACTIONS
        }
        assert set(HARDWARE_USED) == hardware
        kinds = set(manager.hardware_sharers("pi-1"))
        assert set().union(*HARDWARE_USED.values()) == kinds


# ---------------------------------------------------------------------------
# Under load: concurrent claims and releases
# ---------------------------------------------------------------------------


class TestReleaseRace:
    def test_four_threads_one_release_each_round(self, tmp_path):
        """Four threads release the same claim at once, ten times: one
        wins each round, the others get ClaimNotFoundError, and one
        release is recorded per round."""
        m = ResourceManager(get_database(tmp_path / "r4.db"))
        m.create_sbc(name="x")
        for _ in range(10):
            m.claim_sbc("x", "a", "s", "mcp-stdio", 600, "r")
            results = []

            def release(i):
                try:
                    m.release_claim(
                        "x", "s", statement=ReleaseStatement(summary=f"t{i}")
                    )
                    results.append("ok")
                except ClaimNotFoundError:
                    results.append("not found")
                except Exception as exc:  # noqa: BLE001
                    results.append(repr(exc))

            threads = [threading.Thread(target=release, args=(i,)) for i in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            assert sorted(results) == ["not found"] * 3 + ["ok"], results
        rows = m.db.execute(
            "SELECT COUNT(*) AS n FROM audit_log WHERE action='release'"
        )
        assert rows[0]["n"] == 10

    def test_two_releases_one_winner(self, tmp_path):
        path = tmp_path / "r.db"
        m = ResourceManager(get_database(path))
        m.create_sbc(name="a")
        for _ in range(15):
            m.claim_sbc("a", "x", "s1", "mcp-stdio", 600, "r")
            barrier = threading.Barrier(2)
            outcomes = []

            def rel(tag):
                mm = ResourceManager(get_database(path))
                barrier.wait()
                try:
                    mm.release_claim("a", "s1", statement=ReleaseStatement(summary=tag))
                    outcomes.append(("ok", tag))
                except ClaimNotFoundError:
                    outcomes.append(("gone", tag))

            ts = [threading.Thread(target=rel, args=(t,)) for t in ("t1", "t2")]
            for t in ts:
                t.start()
            for t in ts:
                t.join()
            oks = [t for o, t in outcomes if o == "ok"]
            assert len(oks) == 1, outcomes
            last = m.db.execute_one(
                "SELECT release_summary FROM claims ORDER BY id DESC LIMIT 1"
            )
            assert last["release_summary"] == oks[0]
            n = m.db.execute_one(
                "SELECT COUNT(*) FROM audit_log WHERE action='release'"
                " AND entity_type='sbc'"
            )[0]
            assert n == len(
                m.db.execute("SELECT id FROM claims WHERE release_reason='released'")
            )


class TestConcurrentClaimReleaseCustody:
    def test_hammer(self, tmp_path):
        """Four threads claim, act and release one board for six seconds
        while two read its custody: no error on any side, every action
        made under its maker's claim (so none is outside-claim activity),
        and every release stored with its statement."""
        path = tmp_path / "h.db"
        base = ResourceManager(get_database(path))
        base.create_sbc(name="a")
        errors = []
        stop = time.monotonic() + 6

        def worker(i):
            mm = ResourceManager(get_database(path))
            sess = f"mcp-stdio:{i}-1"
            while time.monotonic() < stop:
                try:
                    mm.claim_sbc("a", f"w{i}", sess, "mcp-stdio", 600, "r")
                except ClaimConflict:
                    continue
                except Exception as e:  # noqa: BLE001
                    errors.append(("claim", repr(e)))
                    continue
                try:
                    with audit.activity_context(sess, "mcp"):
                        audit.emit(
                            mm.db,
                            action="power_cycle",
                            entity_type="sbc",
                            entity_id=1,
                            entity_name="a",
                        )
                    mm.release_claim(
                        "a",
                        sess,
                        statement=ReleaseStatement(functional="yes", summary=f"w{i}"),
                    )
                except (ClaimNotFoundError, NotClaimantError):
                    pass
                except Exception as e:  # noqa: BLE001
                    errors.append(("release", repr(e)))

        def reader():
            mm = ResourceManager(get_database(path))
            while time.monotonic() < stop:
                try:
                    blk = mm.get_custody("a", "mcp-stdio:0-1", full=True)
                    # Every power_cycle was under its maker's claim.
                    assert blk["actions_since"] == [], blk["actions_since"]
                except Exception as e:  # noqa: BLE001
                    errors.append(("read", repr(e)))

        ts = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
        ts += [threading.Thread(target=reader) for _ in range(2)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        assert errors == [], errors[:5]
        rows = base.db.execute(
            "SELECT release_reason, release_functional FROM claims"
            " WHERE released_at IS NOT NULL"
        )
        assert rows and all(
            r["release_reason"] == "released" and r["release_functional"] == "yes"
            for r in rows
        )


class TestSinceEdge:
    def test_naive_since_is_utc(self, manager):
        manager.claim_sbc(
            sbc_name="pi-1",
            agent_name="x",
            session_id="s",
            session_kind="mcp-stdio",
            duration_seconds=600,
            reason="r",
            custody_id="me",
        )
        manager.release_claim(sbc_name="pi-1", session_id="s")
        blk = manager.get_custody(
            sbc_name="pi-1", custody_id="me", since="2000-01-01T00:00:00"
        )
        assert blk["history_complete"] is False

    def test_since_future(self, manager):
        manager.claim_sbc(
            sbc_name="pi-1",
            agent_name="x",
            session_id="s",
            session_kind="mcp-stdio",
            duration_seconds=600,
            reason="r",
            custody_id="other",
        )
        blk = manager.get_custody(
            sbc_name="pi-1", custody_id="me", since="2999-01-01T00:00:00Z"
        )
        # Someone holds the board right now; that must still be activity.
        assert blk["activity_since_your_release"] is True, blk


# ---------------------------------------------------------------------------
# Scale: query plans, timings and the claims custody loads (the
# windowed loader against every claim)
# ---------------------------------------------------------------------------


class TestBusyLab:
    """Custody and the observed state read only the rows they need: each
    kind of row about the board and its sharers through (entity_type,
    entity_id, logged_at), never the lab's whole window, and a board's
    latest event through the same index."""

    def _fill(self, manager, rows=20000, boards=20):
        ids = [manager.create_sbc(name=f"b{i}").id for i in range(boards)]
        now = timeutil.now()
        span = 30 * 86400
        with manager.db.connect() as conn:
            conn.executemany(
                "INSERT INTO audit_log (action, entity_type, entity_id,"
                " entity_name, logged_at, actor, source, result)"
                " VALUES (?, 'sbc', ?, ?, ?, 'cli:x', 'cli', 'ok')",
                [
                    (
                        ("serial_send", "power_cycle", "flash_image")[j % 3],
                        ids[j % boards],
                        f"b{j % boards}",
                        timeutil.to_db_ms(now - timedelta(seconds=span * j / rows)),
                    )
                    for j in range(rows)
                ],
            )

    def _spy(self, manager, monkeypatch):
        returned = []
        real = manager._custody_activity

        def spy(start, board_map):
            rows = real(start, board_map)
            returned.append(len(rows))
            return rows

        monkeypatch.setattr(manager, "_custody_activity", spy)
        return returned

    def _plans(self, manager, run, marker):
        """EXPLAIN QUERY PLAN of each query containing ``marker`` that
        ``run`` sends."""
        seen = []
        db = manager.db

        def wrap(real):
            def spy(sql, params=()):
                if marker in sql:
                    seen.append((sql, params))
                return real(sql, params)

            return spy

        db.execute, db.execute_one = wrap(db.execute), wrap(db.execute_one)
        try:
            run()
        finally:
            del db.execute, db.execute_one
        assert seen
        return [
            [r[-1] for r in db.execute(f"EXPLAIN QUERY PLAN {sql}", params)]
            for sql, params in seen
        ]

    def test_only_this_boards_rows_reach_python(self, manager, clock, monkeypatch):
        self._fill(manager)
        manager.assign_power_plug(
            manager.get_sbc_by_name("pi-1").id, PlugType.KASA, "10.0.0.5", 3
        )
        manager.assign_power_plug(
            manager.get_sbc_by_name("pi-2").id, PlugType.KASA, "10.0.0.5", 3
        )
        clock.advance(1)
        _act(manager, "pi-2", "cli:eve", "power_off")
        _act(manager, "pi-1", "cli:eve", "serial_send")
        returned = self._spy(manager, monkeypatch)
        block = _custody(manager, "nobody", full=True)
        # The two actions and the two plug assignments; none of the lab's.
        assert returned == [4]
        assert block["actions_since"] == [
            {"actor": "cli:eve", "counts": {"serial_send": 1}},
            {"actor": "cli:eve", "counts": {"power_off": 1}, "via": "pi-2"},
            {"actor": "internal", "counts": {"assign_power_plug": 1}},
        ]

    def test_recent_baseline_reads_only_its_window(self, manager, clock, monkeypatch):
        self._fill(manager)
        clock.advance(1)
        _claim(manager, custody="me")
        clock.advance(5)
        _release(manager)
        clock.advance(60)
        returned = self._spy(manager, monkeypatch)
        assert _custody(manager, "me")["activity_since_your_release"] is False
        assert returned == [0]

    def _share_everything(self, manager):
        """pi-1 and pi-2 share a plug outlet, an SDWire, a serial device
        and a relay channel: every kind of lookup is in the query."""
        pi1, pi2 = (manager.get_sbc_by_name(n) for n in ("pi-1", "pi-2"))
        sw = manager.create_sdwire_device(name="sw", serial_number="sn")
        for board, port, record in ((pi1, 4100, "relay-a"), (pi2, 4101, "relay-b")):
            # Two records for one relay board: the same channel, shared.
            relay = manager.create_actuator(
                record, DriverName.LCUS1_SERIAL, device_path="/dev/relay0"
            )
            channel = manager.add_actuator_channel(relay.id, 1)
            manager.assign_power_plug(board.id, PlugType.KASA, "10.0.0.5", 3)
            manager.assign_sdwire(board.id, sw.id)
            manager.assign_serial_port(
                board.id, PortType.CONSOLE, "/dev/lab/shared", tcp_port=port
            )
            manager.create_binding(
                board.id,
                "recovery_mode",
                channel.id,
                shape_mode=ShapeMode.LATCH,
                shape_active=ChannelState.CLOSED,
            )

    def _baseline(self, manager, clock, path):
        """The custody id to ask with: none for a fresh one (the whole
        retention window), or "me", released a minute ago."""
        if path == "no-baseline":
            return "never-claimed"
        _claim(manager, custody="me")
        clock.advance(1)
        _release(manager)
        clock.advance(60)
        return "me"

    def _query(self, manager, custody):
        """The custody activity query get_custody sends, and its params."""
        seen = []
        real = manager.db.execute

        def spy(sql, params=()):
            if "binding_names" in sql:
                seen.append((sql, params))
            return real(sql, params)

        manager.db.execute = spy
        try:
            _custody(manager, custody)
        finally:
            del manager.db.execute
        (query,) = seen
        return query

    def _fill_bindings(self, manager, rows, boards=20):
        """``rows`` binding rows on 20 other boards over the window: a
        pre_power_apply on every power-on, and some presses."""
        now = timeutil.now()
        with manager.db.connect() as conn:
            conn.executemany(
                "INSERT INTO audit_log (action, entity_type, entity_id,"
                " entity_name, logged_at, actor, source, result)"
                " VALUES (?, 'binding', ?, ?, ?, 'cli:x', 'cli', 'ok')",
                [
                    (
                        "press" if j % 10 == 0 else "pre_power_apply",
                        1000 + j % (boards * 2),
                        f"b{j % boards}:{('strap', 'reset')[j % 2]}",
                        timeutil.to_db_ms(
                            now - timedelta(seconds=30 * 86400 * j / rows)
                        ),
                    )
                    for j in range(rows)
                ],
            )

    @pytest.mark.parametrize("path", ["no-baseline", "recent-baseline"])
    def test_every_lookup_bounds_logged_at(self, manager, clock, path):
        """Each lookup is bounded by the window start in its index: no
        search on entity_type alone, no scan, no logged_at-only read."""
        self._share_everything(manager)
        custody = self._baseline(manager, clock, path)
        sql, params = self._query(manager, custody)
        plan = [r[-1] for r in manager.db.execute(f"EXPLAIN QUERY PLAN {sql}", params)]
        text = " | ".join(plan)
        reads = [p for p in plan if "audit_log" in p]
        assert not any(p.startswith("SCAN audit_log") for p in plan), text
        assert "idx_audit_log_logged_at" not in text, text
        assert not any(p.endswith("(entity_type=?)") for p in reads), text
        bounded = [p for p in reads if "logged_at>?" in p]
        seeks = [p for p in reads if p not in bounded]
        # By id: sbc, serial_port, actuator_channel, and the sbc and
        # serial_port rows without one, and binding; by name: power_plug,
        # network_address, sdwire, binding, and serial_port and those three
        # again under the kind's other names (#96).
        assert len(bounded) == 14, text
        assert all(
            "idx_audit_log_entity_time (entity_type=? AND entity_id=? AND" in p
            or "idx_audit_log_entity_name_time (entity_type=? AND entity_name=? AND"
            in p
            for p in bounded
        ), text
        # The binding_names CTE: one MIN seek per distinct binding name in
        # each board's "<board>:" range, and other_names, one per distinct
        # name of those four kinds (covering index, no row reads).
        seek = "COVERING INDEX idx_audit_log_entity_name_time (entity_type=? AND"
        assert sorted(p.split(seek)[-1] for p in seeks) == [
            " entity_name>? AND entity_name<?)",
            " entity_name>? AND entity_name<?)",
            " entity_name>?)",
        ], text

    @pytest.mark.parametrize("path", ["no-baseline", "recent-baseline"])
    def test_other_boards_binding_rows_are_not_read(
        self, manager, clock, monkeypatch, path
    ):
        """20000 rows and ~100k binding rows of other boards in the window
        (pre_power_apply
        on every power-on): the query returns only this board's and its
        sharer's rows, and the work it does (SQLite VM steps, counted by a
        progress handler) doesn't grow with them."""
        self._fill(manager)  # 20000 sbc rows of the other boards
        self._share_everything(manager)
        self._fill_bindings(manager, 1000)
        custody = self._baseline(manager, clock, path)
        clock.advance(1)
        _act(manager, "pi-2", "cli:eve", "power_off")
        _act(manager, "pi-1", "cli:eve", "serial_send")

        def work():
            sql, params = self._query(manager, custody)
            conn = sqlite3.connect(manager.db.db_path)
            steps = [0]

            def tick():
                steps[0] += 1
                return 0

            conn.set_progress_handler(tick, 100)
            try:
                rows = conn.execute(sql, params).fetchall()
            finally:
                conn.close()
            return len(rows), steps[0]

        small_rows, small_steps = work()
        self._fill_bindings(manager, 100_000)
        big_rows, big_steps = work()
        assert big_rows == small_rows
        assert big_steps <= small_steps * 1.2 + 50, (small_steps, big_steps)
        returned = self._spy(manager, monkeypatch)
        block = _custody(manager, custody, full=True)
        assert returned == [big_rows]
        # Only pi-1's and pi-2's rows: none of the other boards' bindings.
        assert big_rows < 40
        assert {"actor": "cli:eve", "counts": {"serial_send": 1}} in block[
            "actions_since"
        ]

    def test_latest_board_event_reads_the_entity_indexes(self, manager, clock):
        sw = manager.create_sdwire_device(name="sw", serial_number="sn")
        manager.assign_sdwire(manager.get_sbc_by_name("pi-1").id, sw.id)
        _claim(manager)
        plans = self._plans(manager, lambda: _release(manager), "UNION ALL")
        assert len(plans) >= 3  # power, SD card position, flash
        for plan in plans:
            text = " | ".join(plan)
            searches = [p for p in plan if p.startswith("SEARCH audit_log")]
            assert len(searches) >= 2, text  # by id, by name
            assert all(
                "idx_audit_log_entity (entity_type=? AND entity_id=?" in p
                or "idx_audit_log_entity_time (entity_type=? AND entity_id=?" in p
                or "idx_audit_log_entity_name_time (entity_type=? AND entity_name=?"
                in p
                for p in searches
            ), text
            assert not any(p.startswith("SCAN audit_log") for p in plan), text


class TestManyClaimsOnABoard:
    def test_3000_claims_stay_compact_and_fast(self, manager, clock):
        """A busy agent loop: 3000 claims on one board. The compact block
        stays within its bound and names how many more holders there
        are."""
        # Seeded as release_claim stores them (one claim at a time would
        # take minutes): session i held the board from 2i to 2i+1 s.
        start = clock.now - timedelta(hours=2)
        with manager.db.connect() as conn:
            conn.executemany(
                "INSERT INTO claims (sbc_id, agent_name, session_id, session_kind,"
                " reason, acquired_at, duration_seconds, last_activity, expires_at,"
                " released_at, release_reason, released_by, custody_id,"
                " release_functional)"
                " VALUES (?, 'w', ?, 'mcp-stdio', 'r', ?, 600, ?, ?, ?, 'released',"
                " 'w', ?, 'unknown')",
                [
                    (
                        manager.get_sbc_by_name("pi-1").id,
                        f"mcp-stdio:{i}-1",
                        timeutil.to_db(start + timedelta(seconds=2 * i)),
                        timeutil.to_db(start + timedelta(seconds=2 * i)),
                        timeutil.to_db(start + timedelta(seconds=2 * i + 600)),
                        timeutil.to_db(start + timedelta(seconds=2 * i + 1)),
                        f"mcp-stdio:{i}-1",
                    )
                    for i in range(3000)
                ],
            )
        started = time.perf_counter()
        block = _custody(manager, "mcp-stdio:0-1")
        elapsed = time.perf_counter() - started
        assert block["holders_more"] == "+2994 more: get_custody"
        assert _size(block) <= CUSTODY_COMPACT_MAX_BYTES
        assert elapsed < 10, elapsed  # generous: the bound is the guard


class TestLargeAuditLog:
    def test_get_custody_fast_and_indexed(self, manager):
        m = manager
        path = m.db.db_path
        target = m.create_sbc(name="target")
        noise = [m.create_sbc(name=f"b{i:03d}").id for i in range(200)]
        now = timeutil.now()
        conn = sqlite3.connect(path)
        rows = []
        actions = ["power_cycle", "power_on", "serial_send", "update"]
        for i in range(200_000):
            t = now - timedelta(seconds=i * 6)
            rows.append(
                (
                    actions[i % 4],
                    "sbc",
                    noise[i % 200],
                    f"b{i % 200:03d}",
                    timeutil.to_db_ms(t),
                    "cli:x",
                    "cli",
                    "ok",
                )
            )
        # Lots of pre_power_apply binding rows for the target, and noise.
        for i in range(60_000):
            t = now - timedelta(seconds=i * 3)
            rows.append(
                (
                    "pre_power_apply",
                    "binding",
                    7,
                    f"target:strap{i % 3}",
                    timeutil.to_db_ms(t),
                    "daemon",
                    "daemon",
                    "ok",
                )
            )
        # The target's own history, mostly before the baseline.
        for i in range(30_000):
            t = now - timedelta(days=2, seconds=i)
            rows.append(
                (
                    "power_cycle",
                    "sbc",
                    target.id,
                    "target",
                    timeutil.to_db_ms(t),
                    "cli:y",
                    "cli",
                    "ok",
                )
            )
        conn.executemany(
            "INSERT INTO audit_log (action, entity_type, entity_id, entity_name,"
            " logged_at, actor, source, result) VALUES (?,?,?,?,?,?,?,?)",
            rows,
        )
        # 300 claims of "me" on the target, each released with a statement
        # (as release_claim stores them), the last one ending now.
        end = timeutil.now()
        observed = json.dumps(
            {"power": None, "relays": [], "sdwire": None, "image_flashed": None},
            separators=(",", ":"),
        )
        claims = []
        for k in range(300):
            released = end - timedelta(minutes=10 * (299 - k))
            acquired = released - timedelta(minutes=5)
            claims.append(
                (
                    target.id,
                    "me",
                    "s-me",
                    "mcp-stdio",
                    "fixed",
                    "r",
                    timeutil.to_db(acquired),
                    600,
                    timeutil.to_db(acquired),
                    timeutil.to_db(acquired + timedelta(seconds=600)),
                    timeutil.to_db(released),
                    "released",
                    "me",
                    "me",
                    f"run {k} done",
                    ("yes", "no", "unknown")[k % 3],
                    observed,
                )
            )
        conn.executemany(
            "INSERT INTO claims (sbc_id, agent_name, session_id, session_kind,"
            " hold, reason, acquired_at, duration_seconds, last_activity,"
            " expires_at, released_at, release_reason, released_by, custody_id,"
            " release_summary, release_functional, release_observed)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            claims,
        )
        conn.commit()
        conn.close()
        captured = []
        real_execute = m.db.execute

        def spy(sql, params=()):
            if "binding_ranges" in sql:
                captured.append((sql, params))
            return real_execute(sql, params)

        with patch.object(m.db, "execute", side_effect=spy):
            t0 = time.perf_counter()
            for _ in range(5):
                blk = m.get_custody(sbc_name="target", custody_id="me")
            elapsed = (time.perf_counter() - t0) / 5
        assert blk["activity_since_your_release"] is False, blk
        assert blk["baseline"] == timeutil.iso(end), blk
        # Generous bounds: the query plan below is the guard.
        assert elapsed < 10, elapsed
        sql, params = captured[0]
        conn = sqlite3.connect(path)
        plan = conn.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall()
        conn.close()
        details = [p[-1] for p in plan]
        assert not any(
            d.startswith("SCAN audit_log") or d == "SCAN audit_log" for d in details
        ), details
        # Fresh claim (no baseline): 30-day window over the whole log.
        t0 = time.perf_counter()
        blk = m.get_custody(sbc_name="target", custody_id="stranger", full=True)
        elapsed2 = time.perf_counter() - t0
        assert elapsed2 < 10, elapsed2
        assert blk["history_complete"] is False


def _every_claim(m, sbc_id, *args, **kwargs):
    """The board's claims, every one (as _board_claims loaded them before
    it narrowed to those that can matter): the reference."""
    rows = m.db.execute(
        "SELECT c.*, s.name AS sbc_name FROM claims c"
        " JOIN sbcs s ON s.id = c.sbc_id WHERE c.sbc_id = ? ORDER BY c.id",
        (sbc_id,),
    )
    seconds = {
        (r["id"], column)
        for r in rows
        for column in ("released_at", "expires_at")
        if r[column] and "." not in str(r[column])
    }
    return [Claim.from_row(r) for r in rows], seconds


_FUZZ_CUSTODY = ["me", "you", "them", "cli:eve", "api:bob"]


def _sql_history(m, clock, seed, n=70):
    """A seeded history written straight to the tables, with what the API
    can't easily make: the clock stepping back (ids out of time order),
    pre-v16 ends to the second in either column, unswept expired claims,
    releases long before the horizon, HTTP owners and CLI/REST actors, and
    activity around each claim (some refused)."""
    import random

    rng = random.Random(seed)
    now = clock.now
    t = now - timedelta(days=rng.choice([2, 40]))
    ids = {name: m.get_sbc_by_name(name).id for name in ("pi-1", "pi-2")}
    sessions = {
        "me": ("mcp-stdio:1-1", None, "mcp-stdio"),
        "you": ("mcp-http:9-1:alice", "alice", "mcp-http"),
        "them": ("mcp-stdio:3-3", None, "mcp-stdio"),
        "cli:eve": ("cli-eve@host", None, "cli"),
        "api:bob": ("web:bob", "bob", "web"),
    }
    actors = [
        "mcp-stdio:1-1",
        "mcp-http:9-1:alice",
        "mcp-http:7-7:alice",
        "cli:eve",
        "api:bob",
        "mcp-stdio:3-3",
        "internal",
    ]
    reasons = ["released", "expired", "force-released", "session-lost"]

    def stamp(dt, to_the_second):
        text = timeutil.to_db(dt)
        return text[:19] if to_the_second else text

    open_on = set()
    for i in range(n):
        board = rng.choice(["pi-1", "pi-1", "pi-2"])
        if board in open_on:
            continue
        t += timedelta(seconds=rng.choice([-90, -3, 0.0004, 0.5, 1, 20, 3600]))
        if t > now - timedelta(seconds=5):
            t = now - timedelta(seconds=rng.choice([5, 30, 600]))
        custody = rng.choice(_FUZZ_CUSTODY)
        session, owner, kind = sessions[custody]
        acquired = t
        duration = rng.choice([1, 60, 600])
        expires = acquired + timedelta(seconds=duration)
        last = i == n - 1 or rng.random() < 0.04
        reason = rng.choice(reasons)
        released = None
        if not last:
            if reason == "expired":
                released = expires + timedelta(seconds=rng.choice([0.2, 30, 900]))
            else:
                released = acquired + timedelta(
                    seconds=rng.choice([0.0002, 0.3, duration / 2, duration * 3])
                )
        second_released = rng.random() < 0.25
        second_expires = rng.random() < 0.15
        stated = released is not None and reason == "released"
        fingerprint = '{"k": "v%d"}' % i if stated and rng.random() < 0.6 else None
        with m.db.connect() as conn:
            conn.execute(
                "INSERT INTO claims (sbc_id, agent_name, session_id, session_kind,"
                " owner, reason, acquired_at, duration_seconds, last_activity,"
                " expires_at, released_at, release_reason, released_by,"
                " custody_id, release_functional, release_fingerprint,"
                " release_summary)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    ids[board],
                    f"agent-{i}",
                    session,
                    kind,
                    owner,
                    f"r{i}",
                    timeutil.to_db(acquired),
                    duration,
                    timeutil.to_db(acquired),
                    stamp(expires, second_expires),
                    stamp(released, second_released) if released else None,
                    reason if released else None,
                    "x" if released else None,
                    custody,
                    rng.choice(["yes", "no", "unknown"]) if stated else None,
                    fingerprint,
                    f"s{i}" if stated else None,
                ),
            )
        if released is None:
            open_on.add(board)
        for _ in range(rng.randint(0, 3)):
            at = acquired + timedelta(
                seconds=rng.choice([-1, 0, 0.0005, 0.5, duration, duration + 1])
            )
            with m.db.connect() as conn:
                conn.execute(
                    "INSERT INTO audit_log (action, entity_type, entity_id,"
                    " entity_name, logged_at, actor, source, result)"
                    " VALUES (?, 'sbc', ?, ?, ?, ?, 'x', ?)",
                    (
                        rng.choice(["power_cycle", "update", "flash_image"]),
                        ids[board],
                        board,
                        timeutil.to_db_ms(at),
                        rng.choice(actors),
                        rng.choice(["ok", "ok", "error", "forbidden"]),
                    ),
                )
        t = released or expires
    return rng


def _fuzz_sinces(m, clock, rng):
    """No since, the future, before the history, and a few times on,
    just after and just before stored ends."""
    rows = m.db.execute("SELECT released_at, expires_at FROM claims")
    ends = [r["released_at"] for r in rows if r["released_at"]]
    ends += [r["expires_at"] for r in rows]
    sinces = [None, clock.now + timedelta(hours=1), clock.now - timedelta(days=3)]
    for text in rng.sample(ends, min(3, len(ends))):
        at = timeutil.from_db(text)
        sinces += [at, at + timedelta(microseconds=500), at - timedelta(milliseconds=1)]
    return sinces


class TestWindowedLoaderFuzz:
    """The claims get_custody loads (the window; for the compact block
    only the newest holders and those that can attribute a counted row)
    give the block every claim gives, over seeded SQL-built histories."""

    @pytest.mark.parametrize("seed", range(12))
    def test_windowed_equals_every_claim(self, manager, clock, seed):
        rng = _sql_history(manager, clock, seed)
        mismatches = []
        for sbc in ("pi-1", "pi-2"):
            for custody in [*_FUZZ_CUSTODY, "nobody"]:
                for since in _fuzz_sinces(manager, clock, rng):
                    for retention in (30, 1, 0):
                        for full in (True, False):
                            kwargs = dict(
                                since=since, full=full, retention_days=retention
                            )
                            got = manager.get_custody(sbc, custody, **kwargs)
                            with patch.object(
                                manager,
                                "_board_claims",
                                side_effect=lambda i, *a, **k: _every_claim(manager, i),
                            ):
                                want = manager.get_custody(sbc, custody, **kwargs)
                            if got != want:
                                mismatches.append((sbc, custody, kwargs, got, want))
        assert not mismatches, mismatches[0]

    @pytest.mark.parametrize("seed", range(4))
    def test_compact_counts_every_holder_full_lists(self, manager, clock, seed):
        """The compact block's holders and holders_more are the full
        block's holders, newest first, and how many there are."""
        rng = _sql_history(manager, clock, seed)
        for sbc in ("pi-1", "pi-2"):
            for custody in [*_FUZZ_CUSTODY, "nobody"]:
                for since in _fuzz_sinces(manager, clock, rng):
                    kwargs = dict(since=since, retention_days=30)
                    full = manager.get_custody(sbc, custody, full=True, **kwargs)
                    compact = manager.get_custody(sbc, custody, **kwargs)
                    shown = compact.get("holders_since", [])
                    more = compact.get("holders_more")
                    hidden = int(more.split()[0][1:]) if more else 0
                    assert len(shown) + hidden == len(full["holders_since"])
                    assert [h["acquired_at"] for h in shown] == [
                        h["acquired_at"] for h in full["holders_since"][: len(shown)]
                    ]
                    assert (
                        compact["activity_since_your_release"]
                        is full["activity_since_your_release"]
                    )

    @pytest.mark.parametrize("seed", range(2))
    def test_compact_with_too_many_actors_to_name(self, manager, clock, seed):
        """Past _MAX_NAMED_KEYS the compact block builds every claim in the
        window, and is still the same block."""
        from labctl.core import manager as manager_module

        rng = _sql_history(manager, clock, seed)
        with patch.object(manager_module, "_MAX_NAMED_KEYS", 0):
            for custody in [*_FUZZ_CUSTODY, "nobody"]:
                for since in _fuzz_sinces(manager, clock, rng):
                    got = manager.get_custody("pi-1", custody, since=since)
                    with patch.object(
                        manager,
                        "_board_claims",
                        side_effect=lambda i, *a, **k: _every_claim(manager, i),
                    ):
                        want = manager.get_custody("pi-1", custody, since=since)
                    assert got == want

    def test_not_vacuous(self, manager, clock):
        """The fuzz exercises a loader that really leaves claims out, and
        blocks that differ."""
        _sql_history(manager, clock, 3)
        total = len(manager.db.execute("SELECT id FROM claims WHERE sbc_id = 1"))
        loaded = []
        real = manager._board_claims

        def spy(*args, **kwargs):
            result = real(*args, **kwargs)
            loaded.append(len(result[0]))
            return result

        blocks = set()
        with patch.object(manager, "_board_claims", side_effect=spy):
            for custody in _FUZZ_CUSTODY:
                for retention in (30, 1):
                    block = manager.get_custody(
                        "pi-1", custody, full=True, retention_days=retention
                    )
                    blocks.add(
                        (
                            block["activity_since_your_release"],
                            len(block["holders_since"]),
                            len(block["actions_since"]),
                            block["history_complete"],
                        )
                    )
        assert min(loaded) < total
        assert len(blocks) > 2


class TestBoardClaimsWindow:
    """get_custody loads only the claims that can change the block: the
    result is the one every claim gives."""

    CUSTODY_IDS = ["me", "you", "them", "ci-1", "ci-2"]

    def _history(self, manager, clock, seed):
        """A seeded mix: releases with and without statements, expiries
        (ended at the deadline, swept later or not at all), force releases,
        pre-v16 ends to the second, actions in and out of claims, and a
        board sharing pi-1's outlet with its own holders."""
        import random

        rng = random.Random(seed)
        TestSharedHardware._outlet(None, manager, "pi-1", "pi-2")
        for i in range(60):
            sbc = rng.choice(["pi-1", "pi-1", "pi-2"])
            custody = rng.choice(self.CUSTODY_IDS)
            session = f"mcp-stdio:{i}-1"
            c = _claim(manager, sbc=sbc, session=session, custody=custody, seconds=60)
            clock.advance(rng.choice([0.3, 1, 5]))
            if rng.random() < 0.5:
                _cycle(manager, sbc, rng.choice([session, "cli:eve"]))
            clock.advance(rng.choice([0.2, 2, 10]))
            how = rng.choice(["release", "plain", "expire", "force", "second"])
            if how == "release":
                _release(manager, sbc=sbc, session=session, functional="no")
            elif how == "plain":
                manager.release_claim(sbc, session)
            elif how == "expire":
                clock.advance(61)
                if rng.random() < 0.5:
                    manager.expire_stale_claims(grace_seconds=0)
                else:
                    # Unswept: ends at its deadline; free it for the next.
                    clock.advance(1)
                    manager.expire_stale_claims(grace_seconds=0)
            elif how == "force":
                manager.force_release_claim(sbc, "x")
            else:
                manager.release_claim(sbc, session)
                manager.db.execute_modify(
                    "UPDATE claims SET released_at = substr(released_at, 1, 19)"
                    " WHERE id = ?",
                    (c.id,),
                )
            clock.advance(rng.choice([0.1, 1, 30]))
            if rng.random() < 0.3:
                _act(manager, "pi-1", "cli:eve", "power_on")
        # One claim still open, and one past its deadline nobody swept.
        _claim(manager, sbc="pi-2", session="mcp-stdio:999-1", custody="you", seconds=5)
        clock.advance(10)
        _claim(manager, sbc="pi-1", session="mcp-stdio:998-1", custody="them")

    @pytest.mark.parametrize("seed", [1, 2, 3])
    def test_same_block_as_every_claim(self, manager, clock, seed):
        self._history(manager, clock, seed)
        sinces = [None, clock.now - timedelta(seconds=200), clock.now]
        for sbc in ("pi-1", "pi-2"):
            for custody in [*self.CUSTODY_IDS, "nobody"]:
                for since in sinces:
                    for full in (False, True):
                        for retention in (30, 1):
                            kwargs = dict(
                                since=since, full=full, retention_days=retention
                            )
                            got = manager.get_custody(sbc, custody, **kwargs)
                            with patch.object(
                                manager,
                                "_board_claims",
                                side_effect=lambda i, *a, **k: _every_claim(manager, i),
                            ):
                                want = manager.get_custody(sbc, custody, **kwargs)
                            assert got == want, (sbc, custody, kwargs)

    def test_baseline_lookup_uses_the_custody_index(self, manager):
        """The baseline claim is found on idx_claims_custody, not by
        reading the board's claims."""
        captured = []
        real = manager.db.execute_one

        def spy(sql, params=()):
            if "custody_id = ?" in sql:
                captured.append((sql, params))
            return real(sql, params)

        _claim(manager, custody="me")
        _release(manager)
        with patch.object(manager.db, "execute_one", side_effect=spy):
            manager.get_custody("pi-1", "me")
        assert captured
        sql, params = captured[0]
        for analyze in (False, True):
            with manager.db.connect() as conn:
                if analyze:
                    conn.execute("ANALYZE")
                plan = conn.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall()
            details = " ".join(row[-1] for row in plan)
            assert "USING INDEX idx_claims_custody" in details, details

    def test_compact_holder_count_searches_the_board(self, manager, clock):
        """The compact block's holder count and newest holders search the
        board's claims on an sbc_id index (never a scan of every board's
        claims): an index on (sbc_id, expires_at) is not needed, the count
        over 200k claims on one board taking under 0.1 s."""
        now = clock.now
        for after_id in (None, 7):
            where, params = manager._custody_holders_where(
                "me", now - timedelta(days=30), after_id, now
            )
            for sql in (
                f"SELECT COUNT(*) FROM claims c WHERE c.sbc_id = ? AND {where}",
                f"SELECT c.* FROM claims c WHERE c.sbc_id = ? AND {where}"
                " ORDER BY c.id DESC LIMIT 5",
            ):
                plan = [
                    r[-1]
                    for r in manager.db.execute(
                        "EXPLAIN QUERY PLAN " + sql, (1, *params)
                    )
                ]
                assert any("(sbc_id=?" in d for d in plan), plan
                assert not any(d.startswith("SCAN") for d in plan), plan

    def test_compact_first_claim_on_a_busy_board_builds_few_claims(
        self, manager, clock
    ):
        """No baseline (a new CI run's custody id, or an MCP HTTP
        reconnect's default) on a board with 2,000 claims in the window:
        the compact block builds only the newest holders, and counts the
        rest in SQL."""
        sbc_id = manager.get_sbc_by_name("pi-1").id
        end = clock.now
        rows = []
        for k in range(2000):
            released = end - timedelta(seconds=120 * (2000 - k))
            acquired = released - timedelta(seconds=60)
            rows.append(
                (
                    sbc_id,
                    f"a{k}",
                    f"mcp-stdio:{k}-1",
                    timeutil.to_db(acquired),
                    timeutil.to_db(acquired),
                    timeutil.to_db(acquired + timedelta(seconds=600)),
                    timeutil.to_db(released),
                    f"ci-run-{k}",
                )
            )
        with manager.db.connect() as conn:
            conn.executemany(
                "INSERT INTO claims (sbc_id, agent_name, session_id,"
                " session_kind, reason, acquired_at, duration_seconds,"
                " last_activity, expires_at, released_at, release_reason,"
                " released_by, custody_id, release_functional)"
                " VALUES (?, ?, ?, 'mcp-stdio', 'r', ?, 600, ?, ?, ?,"
                " 'released', 'ci', ?, 'yes')",
                rows,
            )
        loaded = []
        real = manager._board_claims

        def spy(*args, **kwargs):
            result = real(*args, **kwargs)
            loaded.append(len(result[0]))
            return result

        with patch.object(manager, "_board_claims", side_effect=spy):
            block = manager.get_custody("pi-1", "ci-run-new")
        assert block["holders_more"] == "+1995 more: get_custody"
        assert loaded[0] <= CUSTODY_COMPACT_MAX_HOLDERS + 3, loaded

    def test_20k_claims_on_a_board(self, manager, clock):
        """A board claimed every two minutes for four weeks, each run with
        its own custody id: a run's custody reads a handful of claims.
        Generous bound: the plan test is the guard."""
        sbc_id = manager.get_sbc_by_name("pi-1").id
        end = clock.now
        rows = []
        for k in range(20_000):
            released = end - timedelta(seconds=120 * (20_000 - k))
            acquired = released - timedelta(seconds=60)
            rows.append(
                (
                    sbc_id,
                    f"ci-{k}",
                    f"mcp-stdio:{k}-1",
                    timeutil.to_db(acquired),
                    timeutil.to_db(acquired),
                    timeutil.to_db(acquired + timedelta(seconds=600)),
                    timeutil.to_db(released),
                    f"ci-run-{k}",
                )
            )
        with manager.db.connect() as conn:
            conn.executemany(
                "INSERT INTO claims (sbc_id, agent_name, session_id,"
                " session_kind, reason, acquired_at, duration_seconds,"
                " last_activity, expires_at, released_at, release_reason,"
                " released_by, custody_id, release_functional)"
                " VALUES (?, ?, ?, 'mcp-stdio', 'ci run', ?, 600, ?, ?, ?,"
                " 'released', 'ci', ?, 'yes')",
                rows,
            )
        loaded = []
        real = manager._board_claims

        def spy(*args, **kwargs):
            result = real(*args, **kwargs)
            loaded.append(len(result[0]))
            return result

        with patch.object(manager, "_board_claims", side_effect=spy):
            started = time.perf_counter()
            block = manager.get_custody("pi-1", "ci-run-19990", full=True)
            elapsed = time.perf_counter() - started
        assert [h["custody_id"] for h in block["holders_since"]] == [
            f"ci-run-{k}" for k in range(19_999, 19_990, -1)
        ]
        assert loaded == [10]
        assert elapsed < 10, elapsed
