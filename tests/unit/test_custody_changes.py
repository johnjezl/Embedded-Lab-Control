"""Device custody, phase 2 (#86, spec #84 §4): change declarations.

ResourceManager.record_change stores a change under the caller's active
claim; get_custody shows a holder's declared changes in full, and the
compact block (claim_sbc's) within its size cap."""

import json
import random
import threading
from datetime import timedelta
from unittest.mock import patch

import pytest

from labctl.core import audit, timeutil
from labctl.core.custody import (
    COMPACT_CAPS,
    CUSTODY_COMPACT_MAX_BYTES,
    CUSTODY_COMPACT_MAX_HOLDERS,
    CUSTODY_IGNORED_ACTIONS,
    compact_block,
    compact_size,
)
from labctl.core.database import get_database
from labctl.core.manager import ResourceManager
from labctl.core.models import (
    CHANGE_DESCRIPTION_MAX_BYTES,
    CHANGE_REVERT_HINT_MAX_BYTES,
    CHANGES_MAX_PER_CLAIM,
    ChangeCategory,
    ChangeDeclaration,
    Claim,
    ClaimNotFoundError,
    CustodyChange,
    InvalidCategoryError,
    InvalidChangeError,
    NotClaimantError,
    ReleaseReason,
    ReleaseStatement,
    TooManyChangesError,
    UnknownSBCError,
)

MCP_A = "mcp-stdio:100-1"
MCP_B = "mcp-stdio:200-2"
CATEGORIES = [c.value for c in ChangeCategory]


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


def _claim(m, sbc="pi-1", session=MCP_A, owner=None, custody=None, seconds=3600):
    return m.claim_sbc(
        sbc_name=sbc,
        agent_name=session,
        session_id=session,
        session_kind="mcp-stdio",
        duration_seconds=seconds,
        reason="testing",
        owner=owner,
        custody_id=custody,
    )


def _record(m, sbc="pi-1", session=MCP_A, owner=None, **kw):
    kw.setdefault("category", "software")
    kw.setdefault("description", "installed ollama")
    return m.record_change(
        sbc,
        session,
        kw.pop("category"),
        kw.pop("description"),
        kw.pop("revert_hint", None),
        owner=owner,
    )


def _changes(m):
    return [dict(r) for r in m.db.execute("SELECT * FROM custody_changes ORDER BY id")]


def _events(m, action="record_change"):
    rows = m.db.execute(
        "SELECT * FROM audit_log WHERE action = ? ORDER BY id", (action,)
    )
    return [dict(r, details=json.loads(r["details"] or "null")) for r in rows]


def _expires(m, sbc="pi-1"):
    return m.get_open_claim(sbc).expires_at


# ---------------------------------------------------------------------------
# The declaration: checked and normalized when built
# ---------------------------------------------------------------------------


class TestChangeDeclaration:
    @pytest.mark.parametrize("category", CATEGORIES)
    def test_every_category(self, category):
        assert ChangeDeclaration(category, "x").category == category

    @pytest.mark.parametrize(
        "category",
        ["Software", " software", "software ", "SOFTWARE", "", "sw", None, 5, ["boot"]],
    )
    def test_category_is_exact(self, category):
        with pytest.raises(InvalidCategoryError) as exc:
            ChangeDeclaration(category, "x")
        assert exc.value.field == "category"
        assert exc.value.code == "invalid_category"
        assert exc.value.valid_categories == CATEGORIES
        for value in CATEGORIES:
            assert value in str(exc.value)

    def test_category_checked_first(self):
        """The first bad field is named: category before description."""
        with pytest.raises(InvalidCategoryError):
            ChangeDeclaration("nope", None, 5)

    def test_texts_are_stripped(self):
        change = ChangeDeclaration(
            "boot", "  BootOrder 0001  ", "  efibootmgr -o 0000 "
        )
        assert change.description == "BootOrder 0001"
        assert change.revert_hint == "efibootmgr -o 0000"

    @pytest.mark.parametrize(
        "description,why",
        [(None, "required"), ("", "blank"), ("  \n\t", "blank"), (5, "string")],
    )
    def test_description_required(self, description, why):
        with pytest.raises(InvalidChangeError) as exc:
            ChangeDeclaration("software", description)
        assert exc.value.field == "description"
        assert exc.value.code == "invalid_change"
        assert why in str(exc.value)
        assert "None" not in str(exc.value)
        assert not isinstance(exc.value, InvalidCategoryError)
        if description is None:
            assert str(exc.value).startswith("description is required")

    def test_description_limit_in_utf8_bytes(self):
        at_limit = "é" * (CHANGE_DESCRIPTION_MAX_BYTES // 2)  # 2 bytes each
        assert ChangeDeclaration("other", at_limit).description == at_limit
        # Surrounding whitespace doesn't count: it is stripped first.
        assert ChangeDeclaration("other", f"  {at_limit}  ").description == at_limit
        with pytest.raises(InvalidChangeError) as exc:
            ChangeDeclaration("other", at_limit + "a")
        assert exc.value.field == "description"
        assert "1025 bytes" in str(exc.value)

    def test_revert_hint_optional(self):
        assert ChangeDeclaration("other", "x").revert_hint is None
        assert ChangeDeclaration("other", "x", "   ").revert_hint is None

    @pytest.mark.parametrize(
        "hint", ["x" * (CHANGE_REVERT_HINT_MAX_BYTES + 1), 5, {"a": 1}, b"x"]
    )
    def test_revert_hint_invalid(self, hint):
        with pytest.raises(InvalidChangeError) as exc:
            ChangeDeclaration("other", "x", hint)
        assert exc.value.field == "revert_hint"

    def test_revert_hint_at_limit(self):
        hint = "😀" * (CHANGE_REVERT_HINT_MAX_BYTES // 4)
        assert ChangeDeclaration("other", "x", hint).revert_hint == hint


# ---------------------------------------------------------------------------
# record_change: stored under the caller's active claim
# ---------------------------------------------------------------------------


class TestRecordChange:
    def test_stores_and_returns_the_change(self, manager, clock):
        claim = _claim(manager)
        with audit.activity_context(MCP_A, "mcp"):
            change = _record(
                manager,
                category="boot",
                description="  BootOrder now 0001,0000 ",
                revert_hint="efibootmgr -o 0000,0001",
            )
        assert isinstance(change, CustodyChange)
        assert change.claim_id == claim.id
        assert (change.category, change.description, change.revert_hint) == (
            "boot",
            "BootOrder now 0001,0000",
            "efibootmgr -o 0000,0001",
        )
        assert change.actor == MCP_A
        assert change.recorded_at == clock.now
        assert change.to_dict() == {
            "id": change.id,
            "claim_id": claim.id,
            "category": "boot",
            "description": "BootOrder now 0001,0000",
            "revert_hint": "efibootmgr -o 0000,0001",
            "actor": MCP_A,
            "recorded_at": timeutil.iso(clock.now),
        }
        (row,) = _changes(manager)
        assert row["id"] == change.id
        # Stored to the microsecond, UTC, as claim ends are.
        assert row["recorded_at"] == manager._fmt_ts(clock.now)

    def test_append_only_in_order(self, manager, clock):
        _claim(manager)
        for i in range(3):
            _record(manager, description=f"step {i}")
            clock.advance(1)
        assert [r["description"] for r in _changes(manager)] == [
            "step 0",
            "step 1",
            "step 2",
        ]

    def test_heartbeats_the_claim(self, manager, clock):
        _claim(manager, seconds=600)
        before = _expires(manager)
        clock.advance(300)
        _record(manager)
        assert _expires(manager) == before + timedelta(seconds=300)

    def test_activity_row(self, manager):
        claim = _claim(manager)
        with audit.activity_context(MCP_A, "mcp", agent="bot"):
            change = _record(manager, category="storage", description="d" * 200)
        (event,) = _events(manager)
        assert (event["entity_type"], event["entity_name"], event["result"]) == (
            "sbc",
            "pi-1",
            "ok",
        )
        assert event["entity_id"] == claim.sbc_id
        assert (event["actor"], event["agent"]) == (MCP_A, "bot")
        details = event["details"]
        assert (details["category"], details["change"], details["claim"]) == (
            "storage",
            change.id,
            claim.id,
        )
        # The message names the change, cut short.
        assert details["message"].startswith("storage change declared: ddd")
        assert len(details["message"]) < 120

    def test_activity_row_is_custody_ignored(self):
        assert ("record_change", "sbc") in CUSTODY_IGNORED_ACTIONS

    def test_declaring_is_not_activity_for_the_holder(self, manager, clock):
        """Recording is the holder's own work: its next claim sees no
        activity (and an outsider sees the change as the holder's)."""
        _claim(manager, custody="me")
        clock.advance(1)
        with audit.activity_context(MCP_A, "mcp"):
            _record(manager)
        clock.advance(1)
        manager.release_claim("pi-1", MCP_A)
        clock.advance(1)
        block = manager.get_custody("pi-1", "me")
        assert block["activity_since_your_release"] is False
        other = manager.get_custody("pi-1", "someone-else", full=True)
        assert other["actions_since"] == []
        assert len(other["holders_since"][0]["changes"]) == 1


class TestRefusals:
    """Inputs first; then the claim, by release_claim's rule. A refused
    call writes nothing: no change, no activity row, no heartbeat."""

    def _nothing_written(self, m, expires=None):
        assert _changes(m) == []
        assert _events(m) == []
        if expires is not None:
            assert _expires(m) == expires

    @pytest.mark.parametrize("sbc", ["pi-1", "no-such-board"])
    def test_invalid_input_before_the_board_or_claim(self, manager, sbc, clock):
        """On an unknown board, an unclaimed one or one held by someone
        else, a bad input is reported as such: nothing is looked up."""
        with pytest.raises(InvalidCategoryError):
            _record(manager, sbc=sbc, category="kernel")
        with pytest.raises(InvalidChangeError):
            _record(manager, sbc=sbc, description=" ")
        _claim(manager, session=MCP_B)
        with pytest.raises(InvalidCategoryError):
            _record(manager, sbc=sbc, category="kernel")
        self._nothing_written(manager)

    def test_bad_input_does_not_heartbeat(self, manager, clock):
        _claim(manager, seconds=600)
        before = _expires(manager)
        clock.advance(100)
        with pytest.raises(InvalidChangeError):
            _record(manager, revert_hint="x" * 5000)
        self._nothing_written(manager, before)

    def test_unknown_board(self, manager):
        with pytest.raises(UnknownSBCError):
            _record(manager, sbc="nope")
        self._nothing_written(manager)

    def test_no_claim(self, manager):
        with pytest.raises(ClaimNotFoundError):
            _record(manager)
        self._nothing_written(manager)

    def test_someone_elses_claim(self, manager, clock):
        _claim(manager, session=MCP_B, seconds=600)
        before = _expires(manager)
        clock.advance(10)
        with pytest.raises(NotClaimantError):
            _record(manager)
        self._nothing_written(manager, before)

    def test_released_claim(self, manager):
        _claim(manager)
        manager.release_claim("pi-1", MCP_A)
        with pytest.raises(ClaimNotFoundError):
            _record(manager)
        self._nothing_written(manager)

    def test_claim_past_its_deadline_not_swept(self, manager, clock):
        """A claim past its deadline is not active, even before any sweep
        has released it: refused like no claim, and not revived."""
        claim = _claim(manager, seconds=60)
        clock.advance(61)
        assert manager.get_open_claim("pi-1").id == claim.id  # not swept
        with pytest.raises(ClaimNotFoundError):
            _record(manager)
        self._nothing_written(manager, claim.expires_at)

    def test_other_board_claim_does_not_count(self, manager):
        _claim(manager, sbc="pi-2")
        with pytest.raises(ClaimNotFoundError):
            _record(manager, sbc="pi-1")

    def test_same_user_from_another_session(self, manager):
        """D013: an authenticated user's claim is theirs from any session
        (another MCP HTTP connection or server process, REST)."""
        claim = _claim(manager, session="web:alice", owner="alice")
        change = _record(
            manager, session="mcp-http:1-2:alice#other-connection", owner="alice"
        )
        assert change.claim_id == claim.id

    def test_another_user_is_not_the_claimant(self, manager):
        _claim(manager, session="web:alice", owner="alice")
        with pytest.raises(NotClaimantError):
            _record(manager, session="web:bob", owner="bob")
        with pytest.raises(NotClaimantError):  # no owner: session only
            _record(manager, session="mcp-http:1-2:alice")
        self._nothing_written(manager)

    def test_custody_id_grants_nothing(self, manager):
        """Sharing the holder's custody_id doesn't make another session
        the claimant (custody_id is for custody only, D016 decision 2)."""
        _claim(manager, session=MCP_B, custody="task-42")
        with pytest.raises(NotClaimantError):
            _record(manager, session="task-42")

    def test_too_many_changes(self, manager, clock):
        _claim(manager, seconds=600)
        for i in range(CHANGES_MAX_PER_CLAIM):
            _record(manager, description=f"c{i}")
        before = _expires(manager)
        clock.advance(10)
        with pytest.raises(TooManyChangesError) as exc:
            _record(manager, description="one more")
        assert exc.value.code == "too_many_changes"
        assert exc.value.limit == CHANGES_MAX_PER_CLAIM
        assert "summary" in str(exc.value)
        assert len(_changes(manager)) == CHANGES_MAX_PER_CLAIM
        assert len(_events(manager)) == CHANGES_MAX_PER_CLAIM
        assert _expires(manager) == before  # the refused call didn't extend it

    def test_the_limit_is_per_claim(self, manager):
        _claim(manager)
        for i in range(CHANGES_MAX_PER_CLAIM):
            _record(manager, description=f"c{i}")
        manager.release_claim("pi-1", MCP_A)
        _claim(manager)
        _record(manager, description="a new claim starts again")

    def test_a_failure_rolls_everything_back(self, manager, clock):
        """The claim check, the INSERT and the heartbeat are one write
        transaction: if the heartbeat fails, no change is stored."""
        _claim(manager, seconds=600)
        before = _expires(manager)
        clock.advance(10)
        with patch.object(manager, "touch_claim", side_effect=OSError("disk")):
            with pytest.raises(OSError):
                _record(manager)
        self._nothing_written(manager, before)


class TestConcurrency:
    def test_never_recorded_after_the_claim_ended(self, tmp_path):
        """Threads declare changes while another releases the claim, ten
        rounds: each declaration either fails (no claim) or is stored
        under a claim that was still open, never after its release."""
        path = tmp_path / "race.db"
        m = ResourceManager(get_database(path))
        m.create_sbc(name="x")
        for round_ in range(10):
            m.claim_sbc("x", "a", "s", "mcp-stdio", 600, "r")
            barrier = threading.Barrier(4)
            outcomes = []

            def declare(i):
                mm = ResourceManager(get_database(path))
                barrier.wait()
                for j in range(5):
                    try:
                        mm.record_change("x", "s", "other", f"{round_}-{i}-{j}")
                        outcomes.append("ok")
                    except ClaimNotFoundError:
                        outcomes.append("gone")

            def release():
                mm = ResourceManager(get_database(path))
                barrier.wait()
                mm.release_claim("x", "s")

            threads = [threading.Thread(target=declare, args=(i,)) for i in range(3)]
            threads.append(threading.Thread(target=release))
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            assert set(outcomes) <= {"ok", "gone"}
            stored = m.db.execute(
                "SELECT ch.recorded_at, c.released_at FROM custody_changes ch"
                " JOIN claims c ON c.id = ch.claim_id"
                " WHERE ch.description LIKE ?",
                (f"{round_}-%",),
            )
            assert len(stored) == outcomes.count("ok")
            for row in stored:
                assert row["recorded_at"] <= row["released_at"]


class TestRetention:
    def test_changes_are_pruned_with_their_claim(self, manager, clock):
        _claim(manager, custody="a")
        _record(manager)
        manager.release_claim("pi-1", MCP_A)
        clock.advance(86400 * 31)
        assert manager.prune_released_claims(older_than_days=30) == 1
        assert _changes(manager) == []
        block = manager.get_custody("pi-1", "b", full=True)
        assert block["holders_since"] == []


# ---------------------------------------------------------------------------
# Custody: declared changes under their holder
# ---------------------------------------------------------------------------


def _hand_over(m, clock, changes=(), statement=None, session=MCP_A, custody="A"):
    """``session`` claims pi-1 as ``custody``, declares ``changes`` (each
    a (category, description, revert_hint)), releases."""
    _claim(m, session=session, custody=custody)
    clock.advance(1)
    for category, description, hint in changes:
        _record(
            m,
            session=session,
            category=category,
            description=description,
            revert_hint=hint,
        )
        clock.advance(1)
    m.release_claim("pi-1", session, statement=statement)
    clock.advance(1)


class TestShownToTheNextHolder:
    CHANGES = [
        ("software", "installed ollama 0.5", "apt remove ollama"),
        ("boot", "BootOrder 0001,0000", None),
    ]

    def test_next_claimant_sees_them(self, manager, clock):
        """A declares changes and releases; B claims: B's compact block
        shows them under A, B's get_custody shows them in full."""
        _hand_over(
            manager,
            clock,
            self.CHANGES,
            ReleaseStatement(summary="ollama", functional="yes"),
        )
        _claim(manager, session=MCP_B, custody="B")
        block = manager.get_custody("pi-1", "B")
        (holder,) = block["holders_since"]
        assert holder["custody_id"] == "A"
        assert holder["changes"] == [
            {
                "category": "software",
                "description": "installed ollama 0.5",
                "revert_hint": "apt remove ollama",
            },
            {"category": "boot", "description": "BootOrder 0001,0000"},
        ]
        full = manager.get_custody("pi-1", "B", full=True)
        (holder,) = full["holders_since"]
        stored = _changes(manager)
        assert holder["changes"] == [
            {
                "category": c,
                "description": d,
                "revert_hint": h,
                "recorded_at": timeutil.iso(timeutil.from_db(row["recorded_at"])),
            }
            for (c, d, h), row in zip(self.CHANGES, stored)
        ]

    def test_full_mode_every_holder_has_changes(self, manager, clock):
        _hand_over(manager, clock, self.CHANGES, session="s1", custody="one")
        _hand_over(manager, clock, (), session="s2", custody="two")
        full = manager.get_custody("pi-1", "me", full=True)
        by_custody = {h["custody_id"]: h for h in full["holders_since"]}
        assert by_custody["two"]["changes"] == []
        assert len(by_custody["one"]["changes"]) == 2

    def test_compact_key_only_when_declared(self, manager, clock):
        _hand_over(manager, clock, self.CHANGES, session="s1", custody="one")
        _hand_over(manager, clock, (), session="s2", custody="two")
        block = manager.get_custody("pi-1", "me")
        by_custody = {h["custody_id"]: h for h in block["holders_since"]}
        assert "changes" not in by_custody["two"]
        assert len(by_custody["one"]["changes"]) == 2

    def test_a_holder_now_shows_its_changes_so_far(self, manager, clock):
        _claim(manager, session=MCP_B, custody="B")
        _record(manager, session=MCP_B, description="mid-task")
        block = manager.get_custody("pi-1", "me", full=True)
        (holder,) = block["holders_since"]
        assert holder["ended"] == "active"
        assert [c["description"] for c in holder["changes"]] == ["mid-task"]

    def test_own_claims_changes_are_not_listed(self, manager, clock):
        """Your own claim is never another holder, so its changes aren't
        shown back to you."""
        _hand_over(manager, clock, self.CHANGES, custody="A")
        block = manager.get_custody("pi-1", "A", full=True)
        assert block["holders_since"] == []
        assert block["activity_since_your_release"] is False

    def test_expired_holder_keeps_its_changes(self, manager, clock):
        """A claim that ended without a statement still shows what it
        declared: the next holder knows what to look at."""
        _claim(manager, session=MCP_B, custody="B", seconds=60)
        _record(manager, session=MCP_B, category="firmware", description="fw 2.1")
        clock.advance(120)
        manager.expire_stale_claims(grace_seconds=0)
        block = manager.get_custody("pi-1", "me")
        (holder,) = block["holders_since"]
        assert holder["ended"] == "expired"
        assert holder["changes"] == [{"category": "firmware", "description": "fw 2.1"}]

    def test_pruned_claims_changes_are_gone(self, manager, clock):
        _hand_over(manager, clock, self.CHANGES, custody="A")
        clock.advance(86400 * 31)
        manager.prune_released_claims(older_than_days=30)
        _claim(manager, session=MCP_B, custody="B")
        full = manager.get_custody("pi-1", "B", full=True)
        assert full["holders_since"] == []
        assert _changes(manager) == []


class TestSnapshotAndLoading:
    def test_changes_read_in_the_custody_snapshot(self, manager, clock):
        """All of a custody record's reads use one snapshot (D016
        decision 7), the changes included."""
        _hand_over(manager, clock, [("other", "x", None)])
        seen = []
        real = manager._custody_changes

        def spy(ids):
            seen.append(manager.db._snapshot.get() is not None)
            return real(ids)

        with patch.object(manager, "_custody_changes", side_effect=spy):
            for full in (False, True):
                manager.get_custody("pi-1", "me", full=full)
        assert seen == [True, True]

    def test_compact_loads_only_listed_holders(self, manager, clock):
        sessions = [f"s{i}" for i in range(8)]
        for i, session in enumerate(sessions):
            _hand_over(
                manager,
                clock,
                [("other", f"c{i}", None)],
                session=session,
                custody=session,
            )
        asked = []
        real = manager._custody_changes

        def spy(ids):
            asked.append(sorted(ids))
            return real(ids)

        with patch.object(manager, "_custody_changes", side_effect=spy):
            block = manager.get_custody("pi-1", "me")
            manager.get_custody("pi-1", "me", full=True)
        newest = sorted(
            r["id"]
            for r in manager.db.execute(
                "SELECT id FROM claims ORDER BY id DESC LIMIT ?",
                (CUSTODY_COMPACT_MAX_HOLDERS,),
            )
        )
        assert asked[0] == newest
        assert len(asked[1]) == len(sessions)
        assert block["holders_more"] == "+3 more: get_custody"

    def test_no_holders_no_query(self, manager, clock):
        _claim(manager, custody="me")
        manager.release_claim("pi-1", MCP_A)
        with patch.object(manager, "_custody_changes", return_value={}) as spy:
            block = manager.get_custody("pi-1", "me")
        assert block["activity_since_your_release"] is False
        spy.assert_called_once_with([])

    def test_many_holders_in_full(self, manager, clock):
        """More holders than one query's bound parameters: asked in
        chunks, none lost."""
        claims = []
        for i in range(1203):
            claim = _claim(manager, session=f"s{i}", custody=f"c{i}")
            claims.append(claim.id)
            manager.db.execute_insert(
                "INSERT INTO custody_changes (claim_id, category, description,"
                " recorded_at) VALUES (?, 'other', ?, ?)",
                (claim.id, f"d{i}", manager._fmt_ts(clock.now)),
            )
            manager.release_claim("pi-1", f"s{i}")
        found = manager._custody_changes(claims)
        assert len(found) == 1203
        assert found[claims[-1]][0].description == "d1202"


class TestPhaseOneUnchanged:
    """A block in which no listed holder declared changes is byte for byte
    the block without the feature."""

    def _history(self, m, clock, n=7):
        for i in range(n):
            _hand_over(
                m,
                clock,
                [],
                ReleaseStatement(
                    summary="s" * 300, functional="no", functional_state="f" * 200
                ),
                session=f"s{i}",
                custody=f"holder-{i}",
            )

    @pytest.mark.parametrize("full", [False, True])
    def test_no_changes_anywhere(self, manager, clock, full):
        self._history(manager, clock)
        block = manager.get_custody("pi-1", "me", full=full)
        with patch.object(manager, "_custody_changes", return_value={}):
            assert manager.get_custody("pi-1", "me", full=full) == block
        if not full:
            assert all("changes" not in h for h in block["holders_since"])

    def test_changes_of_unlisted_holders_change_nothing(self, manager, clock):
        """The oldest holders' changes (beyond the 5 a compact block
        lists) leave the compact block as it was."""
        _hand_over(
            manager,
            clock,
            [("other", "z" * 900, "y" * 900)] * 3,
            session="old",
            custody="old",
        )
        self._history(manager, clock, n=CUSTODY_COMPACT_MAX_HOLDERS)
        with_changes = manager.get_custody("pi-1", "me")
        manager.db.execute_modify("DELETE FROM custody_changes")
        assert manager.get_custody("pi-1", "me") == with_changes
        assert json.dumps(with_changes).count('"changes"') == 0


# ---------------------------------------------------------------------------
# The compact block: change texts within the cap
# ---------------------------------------------------------------------------

T = timeutil.from_db("2026-12-06 12:00:00.123456")


def _holder(i, text="a", released=True, statement=True):
    return Claim(
        id=i,
        sbc_id=1,
        agent_name=f"agent-{i}",
        session_id=f"s{i}",
        session_kind="mcp-stdio",
        reason="r",
        acquired_at=T,
        duration_seconds=1,
        expires_at=T,
        released_at=T if released else None,
        release_reason=ReleaseReason.RELEASED if released else None,
        release_summary=text * 10 if statement else None,
        release_functional="yes" if statement else None,
        custody_id=f"c{i}",
    )


def _change(claim_id, n, text="d", hint=None):
    return CustodyChange(
        id=n,
        claim_id=claim_id,
        category="software",
        description=text,
        revert_hint=hint,
        recorded_at=T,
    )


HEAD = {
    "activity_since_your_release": True,
    "baseline": timeutil.iso(T),
    "history_complete": True,
}


def _block(holders, changes, actions=(), fingerprint=None):
    return compact_block(
        dict(HEAD),
        holders[0],
        {c.id: T for c in holders},
        holders,
        list(actions),
        fingerprint,
        changes=changes,
    )


class TestCompactChanges:
    def test_count_never_under_reports(self):
        """More rows than record_change's cap (written around it, e.g. by
        hand): the count is what is there, not the cap (#86)."""
        holder = _holder(1)
        many = [_change(1, n, "x" * 80) for n in range(CHANGES_MAX_PER_CLAIM + 50)]
        block = _block([holder], {1: many})
        (entry,) = block["holders_since"]
        assert entry["changes"] == CHANGES_MAX_PER_CLAIM + 50
        assert compact_size(block) <= CUSTODY_COMPACT_MAX_BYTES

    def test_texts_cut_to_compact_caps(self):
        holder = _holder(1)
        change = _change(1, 1, "é" * 500, "😀" * 100)
        (entry,) = _block([holder], {1: [change]})["holders_since"]
        (shown,) = entry["changes"]
        assert shown["category"] == "software"
        assert (
            len(json.dumps(shown["description"])) - 2 <= COMPACT_CAPS.change_description
        )
        assert (
            len(json.dumps(shown["revert_hint"])) - 2 <= COMPACT_CAPS.change_revert_hint
        )
        assert shown["description"].endswith("…")
        assert "recorded_at" not in shown

    def test_none_declared_is_the_block_without_changes(self):
        holders = [_holder(i) for i in range(9, 0, -1)]
        plain = compact_block(
            dict(HEAD), holders[0], {c.id: T for c in holders}, holders, [], None
        )
        assert _block(holders, {}) == plain
        assert _block(holders, None) == plain
        # Changes of a holder beyond the five listed: the same block.
        assert _block(holders, {holders[-1].id: [_change(1, 1)]}) == plain

    def test_texts_become_counts_before_any_holder_is_dropped(self):
        """Three holders whose change texts don't fit together: the oldest
        holders' texts become counts first, as many as needed, the newest
        keeps its list, and all three stay listed."""
        holders = [_holder(i) for i in range(3, 0, -1)]
        one = {c.id: [_change(c.id, 1, "x" * 300, "y" * 100)] for c in holders}
        block = _block(holders, one)  # one change each: all three fit
        assert all(isinstance(e["changes"], list) for e in block["holders_since"])
        two = {
            c.id: [_change(c.id, n, "x" * 300, "y" * 100) for n in range(2)]
            for c in holders
        }
        block = _block(holders, two)
        assert compact_size(block) <= CUSTODY_COMPACT_MAX_BYTES
        entries = block["holders_since"]
        assert len(entries) == 3 and "holders_more" not in block
        assert [e["changes"] for e in entries[1:]] == [2, 2]
        assert (
            entries[0]["changes"]
            == [
                {
                    "category": "software",
                    "description": "x" * 74 + "…",
                    "revert_hint": "y" * 42 + "…",
                }
            ]
            * 2
        )

    def test_holders_dropped_then_texts_back(self):
        """When counts aren't enough, holders are dropped (as many as
        without changes); the remaining holders get their texts back where
        they now fit."""
        holders = [
            Claim(
                **{**_holder(i).__dict__, "agent_name": "n" * 300, "reason": "r" * 300}
            )
            for i in range(5, 0, -1)
        ]
        plain = _block(holders, {})
        changes = {c.id: [_change(c.id, 1, "short")] for c in holders}
        block = _block(holders, changes)
        assert compact_size(block) <= CUSTODY_COMPACT_MAX_BYTES
        assert len(block["holders_since"]) == len(plain["holders_since"]) < 5
        assert block["holders_more"] == plain["holders_more"]
        for entry in block["holders_since"]:
            assert entry["changes"] == [
                {"category": "software", "description": "short"}
            ]

    def test_counts_are_ints(self):
        holders = [_holder(i) for i in range(5, 0, -1)]
        changes = {
            c.id: [_change(c.id, n, "x" * 900) for n in range(10)] for c in holders
        }
        block = _block(holders, changes)
        for entry in block["holders_since"]:
            assert entry["changes"] == 10 or isinstance(entry["changes"], list)
        assert compact_size(block) <= CUSTODY_COMPACT_MAX_BYTES

    def test_random_changes_stay_within_the_cap(self):
        rng = random.Random(86)
        alphabet = 'aé€\U0001f600"\\\x01 '
        for _ in range(200):
            n = rng.randint(1, 9)
            holders = [_holder(i, released=rng.random() < 0.8) for i in range(n, 0, -1)]
            changes = {
                c.id: [
                    _change(
                        c.id,
                        k,
                        "".join(
                            rng.choice(alphabet) for _ in range(rng.randint(1, 400))
                        ),
                        rng.choice(
                            [None, "".join(rng.choice(alphabet) for _ in range(80))]
                        ),
                    )
                    for k in range(rng.randint(0, 12))
                ]
                for c in holders
            }
            actions = [
                {
                    "actor": f"cli:{k}" * rng.randint(1, 20),
                    "counts": {"power_on": k + 1},
                }
                for k in range(rng.randint(0, 8))
            ]
            block = _block(holders, changes, actions, {"k": "v" * rng.randint(0, 900)})
            assert compact_size(block) <= CUSTODY_COMPACT_MAX_BYTES, block
            # A listed holder that declared none has no key; one that did has
            # a list or its count.
            for entry, claim in zip(block["holders_since"], holders):
                declared = changes[claim.id]
                if not declared:
                    assert "changes" not in entry
                elif isinstance(entry["changes"], int):
                    assert entry["changes"] == len(declared)
                else:
                    assert len(entry["changes"]) == len(declared)


class TestManagerCompactWorstCase:
    def test_many_holders_many_long_changes(self, manager, clock):
        """Through the manager: nine holders, each with the most changes,
        long and non-ASCII, and long statements. The claim's compact block
        stays within the cap, with counts."""
        fp = {f"k{i}": "😀" * 10 for i in range(32)}
        for i in range(9):
            session = f"s{i}"
            _claim(manager, session=session, custody=f"{i}" + "😀" * 127)
            for k in range(CHANGES_MAX_PER_CLAIM):
                _record(
                    manager,
                    session=session,
                    category=CATEGORIES[k % len(CATEGORIES)],
                    description="😀" * 256,
                    revert_hint="é" * 512,
                )
            manager.release_claim(
                "pi-1",
                session,
                statement=ReleaseStatement(
                    summary="😀" * 512,
                    functional_state="😀" * 256,
                    functional="no",
                    fingerprint=fp,
                ),
            )
            clock.advance(1)
        block = manager.get_custody("pi-1", "me")
        assert compact_size(block) <= CUSTODY_COMPACT_MAX_BYTES
        assert all(
            h["changes"] == CHANGES_MAX_PER_CLAIM for h in block["holders_since"]
        )
        full = manager.get_custody("pi-1", "me", full=True)
        assert all(
            len(h["changes"]) == CHANGES_MAX_PER_CLAIM for h in full["holders_since"]
        )


class TestErrorMessages:
    def test_a_huge_bad_category_is_quoted_short(self):
        with pytest.raises(InvalidCategoryError) as exc:
            ChangeDeclaration("x" * 1_000_000, "d")
        message = str(exc.value)
        assert len(message) < 200
        assert message.endswith("…")
        assert "got 'xxxx" in message

    def test_a_short_bad_category_is_quoted_whole(self):
        with pytest.raises(InvalidCategoryError) as exc:
            ChangeDeclaration("kernel", "d")
        assert str(exc.value).endswith("got 'kernel'")

    def test_missing_category_is_required(self):
        with pytest.raises(InvalidCategoryError) as exc:
            ChangeDeclaration(None, "d")
        message = str(exc.value)
        assert message.startswith("category is required: one of software, boot")
        assert "None" not in message
        assert exc.value.valid_categories == CATEGORIES


class TestLoneSurrogates:
    """Text with no UTF-8 form is refused, naming its field, instead of
    crashing (#86); release statements share the helper."""

    @pytest.mark.parametrize(
        "args,field",
        [
            (("other", "x\ud800"), "description"),
            (("other", "x", "\udcff"), "revert_hint"),
        ],
    )
    def test_change(self, args, field):
        with pytest.raises(InvalidChangeError) as exc:
            ChangeDeclaration(*args)
        assert exc.value.field == field
        assert "surrogate" in str(exc.value)
        assert "\\ud" in str(exc.value)  # quoted escaped, not raw

    def test_record_change_writes_nothing(self, manager):
        _claim(manager)
        with pytest.raises(InvalidChangeError):
            _record(manager, description="\ud800")
        assert _changes(manager) == []

    @pytest.mark.parametrize(
        "kw,field",
        [
            ({"summary": "x\ud800"}, "summary"),
            ({"functional_state": "\udc00"}, "functional_state"),
            ({"fingerprint": {"k": "v\ud800"}}, "fingerprint"),
            ({"fingerprint": {"\ud800": "v"}}, "fingerprint"),
        ],
    )
    def test_release_statement(self, manager, kw, field):
        from labctl.core.models import InvalidReleaseStatementError

        with pytest.raises(InvalidReleaseStatementError) as exc:
            ReleaseStatement(**kw)
        assert exc.value.field == field
        claim = _claim(manager)
        assert manager.get_active_claim("pi-1").id == claim.id  # nothing released

    @pytest.mark.parametrize(
        "fingerprint,message",
        [
            (
                {"a": "1", "kernel": "6.1\ud800"},
                "fingerprint value of 'kernel' is not valid text: it has"
                " '\\ud800' at character 3,",
            ),
            (
                {"a": "1", "x\udcffy": "v"},
                "fingerprint key 'x\\udcffy' is not valid text: it has"
                " '\\udcff' at character 1,",
            ),
        ],
    )
    def test_fingerprint_position_within_the_key_or_value(self, fingerprint, message):
        """The position is within the offending key or value, not within
        the compact JSON (#86)."""
        from labctl.core.models import InvalidReleaseStatementError

        with pytest.raises(InvalidReleaseStatementError) as exc:
            ReleaseStatement(fingerprint=fingerprint)
        assert str(exc.value).startswith(message), str(exc.value)

    def test_summary_message_unchanged(self):
        from labctl.core.models import InvalidReleaseStatementError

        with pytest.raises(InvalidReleaseStatementError) as exc:
            ReleaseStatement(summary="ab\ud800")
        assert str(exc.value) == (
            "summary is not valid text: it has '\\ud800' at character 2, which"
            " has no UTF-8 form (a lone surrogate); remove it"
        )
