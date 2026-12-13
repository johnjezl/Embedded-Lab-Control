"""Custody phase 3 (#87, spec #84): the core parts of the dashboard's
custody timeline.

- get_custody(board_history=True): no identity, the board's history,
  nobody's custody.
- ``actions_by_period``: the full block's actions placed between and
  during the holders.
- ResourceManager.custody_status: the badges' batched lookup.
"""

from collections import Counter
from datetime import timedelta
from unittest.mock import patch

import pytest

from labctl.core import audit, timeutil
from labctl.core.custody import FULL_CAPS, warning_text
from labctl.core.manager import ResourceManager
from labctl.core.models import Claim, CustodyStatus, PlugType
from tests.unit.test_custody import MCP_A, MCP_B, _act, _claim, _release

MCP_C = "mcp-stdio:300-3"


@pytest.fixture(autouse=True)
def reset_audit_context():
    audit.set_context("internal", "internal")
    yield
    audit.set_context("internal", "internal")


@pytest.fixture
def manager(tmp_path, clock):
    from labctl.core.database import get_database

    m = ResourceManager(get_database(tmp_path / "lab.db"))
    m.create_sbc(name="pi-1")
    m.create_sbc(name="pi-2")
    return m


def _totals(entries):
    """Counts per (actor, via, label) of actions_since-shaped entries."""
    found = Counter()
    for entry in entries:
        for label, n in entry["counts"].items():
            found[(entry["actor"], entry.get("via"), label)] += n
    return found


def _acknowledged_claim(m, session, agent, seconds=3600):
    return m.claim_sbc(
        sbc_name="pi-1",
        agent_name=agent,
        session_id=session,
        session_kind="mcp-stdio",
        duration_seconds=seconds,
        reason="testing",
        acknowledge_nonfunctional=True,
    )


def _period_totals(block):
    found = Counter()
    for period in block["actions_by_period"]:
        found += _totals(period["actions"])
    return found


def _history(m, clock):
    """pi-1's history, oldest first:

    - eve power-cycles pi-1 (before any holder);
    - A holds it ("a"), declares nothing; bob updates the board meanwhile
      (by someone else, during A's claim); A releases functional yes;
    - eve powers pi-1 on (between A and B);
    - B holds it ("b") and is force-released;
    - C holds it ("c") and it expires (unswept);
    - eve powers pi-1 off (after C ended).
    """
    _act(m, "pi-1", "cli:eve", "power_cycle")
    clock.advance(10)
    _claim(m, session=MCP_A, custody="a", agent="A")
    clock.advance(10)
    with audit.activity_context("cli:bob", "cli"):
        m.update_sbc(m.get_sbc_by_name("pi-1").id, description="bench")
    clock.advance(10)
    _release(m, session=MCP_A, functional="yes", summary="done")
    clock.advance(10)
    _act(m, "pi-1", "cli:eve", "power_on")
    clock.advance(10)
    _claim(m, session=MCP_B, custody="b", agent="B")
    clock.advance(10)
    m.force_release_claim("pi-1", "stuck")
    clock.advance(10)
    _claim(m, session=MCP_C, custody="c", agent="C", seconds=60)
    clock.advance(120)
    _act(m, "pi-1", "cli:eve", "power_off")
    clock.advance(10)


# ---------------------------------------------------------------- no identity


class TestNoIdentity:
    def test_none_without_board_history_is_refused(self, manager):
        from labctl.core.models import InvalidCustodyIdError

        with pytest.raises(InvalidCustodyIdError):
            manager.get_custody("pi-1", None, full=True)

    def test_board_history_takes_no_custody_id(self, manager):
        with pytest.raises(TypeError):
            manager.get_custody("pi-1", "me", full=True, board_history=True)

    def test_every_claim_is_a_holder(self, manager, clock):
        _history(manager, clock)
        block = manager.get_custody("pi-1", None, full=True, board_history=True)
        assert [h["agent_name"] for h in block["holders_since"]] == ["C", "B", "A"]
        assert block["baseline"] is None
        assert block["history_complete"] is False
        assert block["activity_since_your_release"] is True

    def test_nothing_dropped_as_own_work(self, manager, clock):
        """Each holder's own rows are under its claim (dropped as the
        holder's); every other row counts, whoever made it."""
        _history(manager, clock)
        block = manager.get_custody("pi-1", None, full=True, board_history=True)
        assert block["actions_since"] == [
            {"actor": "cli:bob", "counts": {"update_sbc": 1}},
            {
                "actor": "cli:eve",
                "counts": {"power_cycle": 1, "power_off": 1, "power_on": 1},
            },
        ]

    def test_same_as_an_identity_with_no_claims(self, manager, clock):
        """For the same window, no identity reports what an identity with
        no claim on the board reports (the CLI's agreement)."""
        _history(manager, clock)
        since = timeutil.iso(timeutil.now() - timedelta(days=30))
        nobody = manager.get_custody(
            "pi-1", None, since=since, full=True, board_history=True
        )
        stranger = manager.get_custody("pi-1", "stranger", since=since, full=True)
        assert nobody == stranger
        horizon = manager.get_custody("pi-1", None, full=True, board_history=True)
        for key in ("holders_since", "actions_since", "last_fingerprint"):
            assert horizon[key] == nobody[key]

    def test_an_id_matching_a_claim_is_not_own(self, manager, clock):
        """With an identity, its claims are own and left out; with none,
        they are holders."""
        _history(manager, clock)
        as_a = manager.get_custody("pi-1", "a", full=True)
        assert [h["agent_name"] for h in as_a["holders_since"]] == ["C", "B"]
        nobody = manager.get_custody("pi-1", None, full=True, board_history=True)
        assert "A" in [h["agent_name"] for h in nobody["holders_since"]]

    def test_claim_without_custody_id_is_a_holder(self, manager, clock):
        """A claim stored with no custody_id is nobody's own either."""
        _claim(manager, session=MCP_A, custody="a", agent="A")
        clock.advance(5)
        _release(manager, session=MCP_A)
        manager.db.execute("UPDATE claims SET custody_id = NULL")
        block = manager.get_custody("pi-1", None, full=True, board_history=True)
        assert [h["custody_id"] for h in block["holders_since"]] == [None]
        compact = manager.get_custody("pi-1", None, board_history=True)
        assert [h["custody_id"] for h in compact["holders_since"]] == [None]

    def test_warning_names_the_last_holder(self, manager, clock):
        _claim(manager, session=MCP_A, custody="a", agent="A")
        clock.advance(5)
        _release(manager, session=MCP_A, functional="no", functional_state="dead")
        block = manager.get_custody("pi-1", None, full=True, board_history=True)
        assert block["warning"] == "last holder A released it as not functional: dead"
        # With the holder's own identity it is "you".
        assert manager.get_custody("pi-1", "a", full=True)["warning"].startswith(
            "you released it"
        )

    def test_compact_mode(self, manager, clock):
        _history(manager, clock)
        compact = manager.get_custody("pi-1", None, board_history=True)
        assert [h["agent_name"] for h in compact["holders_since"]] == ["C", "B", "A"]
        assert "actions_by_period" not in compact

    def test_since(self, manager, clock):
        _history(manager, clock)
        since = timeutil.now() - timedelta(seconds=135)  # after B ended
        block = manager.get_custody(
            "pi-1", None, since=since, full=True, board_history=True
        )
        assert [h["agent_name"] for h in block["holders_since"]] == ["C"]
        assert block["baseline"] == timeutil.iso(since)

    def test_board_without_history(self, manager):
        block = manager.get_custody("pi-2", None, full=True, board_history=True)
        assert block["holders_since"] == []
        assert block["actions_since"] == []
        assert block["actions_by_period"] == []
        assert block["last_fingerprint"] is None
        assert "warning" not in block


# ---------------------------------------------------------- actions_by_period


class TestActionsByPeriod:
    def test_periods_are_placed_newest_first(self, manager, clock):
        _history(manager, clock)
        block = manager.get_custody("pi-1", None, full=True, board_history=True)
        holders = {h["agent_name"]: h for h in block["holders_since"]}
        a, c = holders["A"], holders["C"]
        b = holders["B"]
        assert block["actions_by_period"] == [
            {
                "from": c["ended_at"],
                "to": None,
                "during": False,
                "actions": [{"actor": "cli:eve", "counts": {"power_off": 1}}],
            },
            {
                "from": a["ended_at"],
                "to": b["acquired_at"],
                "during": False,
                "actions": [{"actor": "cli:eve", "counts": {"power_on": 1}}],
            },
            {
                "from": a["acquired_at"],
                "to": a["ended_at"],
                "during": True,
                "actions": [{"actor": "cli:bob", "counts": {"update_sbc": 1}}],
            },
            {
                "from": None,  # the start: no baseline, the horizon
                "to": a["acquired_at"],
                "during": False,
                "actions": [{"actor": "cli:eve", "counts": {"power_cycle": 1}}],
            },
        ]

    def test_sums_equal_actions_since(self, manager, clock):
        _history(manager, clock)
        blocks = [manager.get_custody("pi-1", None, full=True, board_history=True)]
        blocks += [
            manager.get_custody("pi-1", c, full=True) for c in ("a", "b", "stranger")
        ]
        for block in blocks:
            assert _period_totals(block) == _totals(block["actions_since"])

    def test_with_a_baseline_the_first_gap_starts_there(self, manager, clock):
        _claim(manager, session=MCP_A, custody="me", agent="me")
        clock.advance(5)
        _release(manager, session=MCP_A)
        clock.advance(5)
        _act(manager, "pi-1", "cli:eve", "power_on")
        block = manager.get_custody("pi-1", "me", full=True)
        [period] = block["actions_by_period"]
        assert period["from"] == block["baseline"]
        assert period["to"] is None and period["during"] is False

    def test_during_an_active_claim(self, manager, clock):
        _claim(manager, session=MCP_B, custody="b", agent="B")
        clock.advance(5)
        _act(manager, "pi-1", "cli:eve", "power_on")
        block = manager.get_custody("pi-1", None, full=True, board_history=True)
        [holder] = block["holders_since"]
        assert block["actions_by_period"] == [
            {
                "from": holder["acquired_at"],
                "to": None,
                "during": True,
                "actions": [{"actor": "cli:eve", "counts": {"power_on": 1}}],
            }
        ]

    def test_holder_own_rows_are_in_no_period(self, manager, clock):
        _claim(manager, session=MCP_B, custody="b", agent="B")
        clock.advance(5)
        _act(manager, "pi-1", MCP_B, "power_on")
        block = manager.get_custody("pi-1", None, full=True, board_history=True)
        assert block["actions_since"] == []
        assert block["actions_by_period"] == []

    def test_shared_hardware_keeps_via(self, manager, clock):
        from tests.unit.test_custody import _cycle

        for name in ("pi-1", "pi-2"):
            sbc = manager.get_sbc_by_name(name)
            manager.assign_power_plug(sbc.id, PlugType.TASMOTA, "10.0.0.9", 1)
        clock.advance(5)
        _cycle(manager, "pi-2", "cli:eve")
        block = manager.get_custody("pi-1", None, full=True, board_history=True)
        cycles = [
            e
            for p in block["actions_by_period"]
            for e in p["actions"]
            if e["actor"] == "cli:eve"
        ]
        assert cycles == [
            {"actor": "cli:eve", "counts": {"power_cycle": 1}, "via": "pi-2"}
        ]
        assert _period_totals(block) == _totals(block["actions_since"])

    def test_compact_blocks_unchanged(self, manager, clock):
        """Compact blocks (claim_sbc's) don't have the key, with or without
        activity."""
        _history(manager, clock)
        for custody in ("a", "stranger"):
            compact = manager.get_custody("pi-1", custody)
            assert "actions_by_period" not in compact
        _claim(manager, sbc="pi-2", session=MCP_A, custody="q")
        clock.advance(1)
        _release(manager, sbc="pi-2", session=MCP_A)
        assert list(manager.get_custody("pi-2", "q")) == [
            "activity_since_your_release",
            "baseline",
            "history_complete",
        ]


# ------------------------------------------------------------- custody_status


class TestCustodyStatus:
    def _status(self, m, sbc="pi-1"):
        return m.custody_status()[sbc]

    def _same_warning_as_custody(self, m, sbc="pi-1"):
        block = m.get_custody(sbc, None, full=True, board_history=True)
        assert self._status(m, sbc).warning == block.get("warning")

    def test_no_history(self, manager):
        assert manager.custody_status() == {
            "pi-1": CustodyStatus(),
            "pi-2": CustodyStatus(),
        }

    def test_one_board_and_unknown_board(self, manager):
        assert list(manager.custody_status("pi-2")) == ["pi-2"]
        assert manager.custody_status("nope") == {}

    def test_functional_no(self, manager, clock):
        _claim(manager, agent="A")
        clock.advance(5)
        _release(manager, functional="no", functional_state="dead")
        status = self._status(manager)
        assert status.not_functional and not status.no_statement
        assert status.warning == "last holder A released it as not functional: dead"
        assert status.ack_required is False and status.ack_pending is False
        self._same_warning_as_custody(manager)
        assert self._status(manager, "pi-2") == CustodyStatus()

    @pytest.mark.parametrize("functional", ["yes", "unknown", None])
    def test_functional_yes_or_unknown_no_badge(self, manager, clock, functional):
        _claim(manager)
        clock.advance(5)
        if functional is None:
            _release(manager)  # no statement fields: functional unknown
        else:
            _release(manager, functional=functional)
        assert self._status(manager) == CustodyStatus()
        self._same_warning_as_custody(manager)

    def test_expired_unswept(self, manager, clock):
        _claim(manager, agent="A", seconds=60)
        clock.advance(120)  # past its deadline; no sweep has run
        status = self._status(manager)
        assert status.no_statement and not status.not_functional
        assert status.warning == (
            "last holder A ended without a statement (expired); state unknown"
        )
        self._same_warning_as_custody(manager)

    def test_expired_swept(self, manager, clock):
        _claim(manager, agent="A", seconds=60)
        clock.advance(120)
        manager.expire_stale_claims(grace_seconds=0)
        assert self._status(manager).no_statement
        self._same_warning_as_custody(manager)

    def test_force_released(self, manager, clock):
        _claim(manager, agent="A")
        manager.force_release_claim("pi-1", "stuck")
        status = self._status(manager)
        assert status.no_statement and not status.not_functional
        assert "(force-released)" in status.warning
        self._same_warning_as_custody(manager)

    def test_session_lost(self, manager, clock):
        _claim(manager, session="mcp-stdio:999999999-1", agent="ghost", seconds=60)
        clock.advance(200)
        assert manager.release_dead_sessions(grace_seconds=60) == 1
        status = self._status(manager)
        assert status.no_statement
        assert "(session-lost)" in status.warning
        self._same_warning_as_custody(manager)

    def test_active_claim_after_a_broken_release(self, manager, clock):
        _claim(manager, session=MCP_A, agent="A")
        clock.advance(5)
        _release(manager, session=MCP_A, functional="no")
        clock.advance(5)
        _claim(manager, session=MCP_B, agent="B")
        status = self._status(manager)
        assert status.not_functional and not status.no_statement
        self._same_warning_as_custody(manager)

    def test_active_claim_alone_no_badge(self, manager, clock):
        _claim(manager)
        assert self._status(manager) == CustodyStatus()

    def test_ack_indicator(self, manager, clock):
        sbc = manager.get_sbc_by_name("pi-1")
        manager.update_sbc(sbc.id, custody_ack_required=True)
        assert self._status(manager) == CustodyStatus(ack_required=True)
        _claim(manager, session=MCP_A)
        clock.advance(5)
        _release(manager, session=MCP_A, functional="no")
        status = self._status(manager)
        assert status.ack_required and status.ack_pending
        assert status.not_functional
        # A later "yes" clears it.
        _acknowledged_claim(manager, MCP_B, "B")
        clock.advance(5)
        _release(manager, session=MCP_B, functional="yes")
        assert self._status(manager) == CustodyStatus(ack_required=True)

    @pytest.mark.parametrize("functional", ["yes", "unknown"])
    def test_later_statement_clears_not_functional(self, manager, clock, functional):
        _claim(manager, session=MCP_A)
        clock.advance(5)
        _release(manager, session=MCP_A, functional="no")
        clock.advance(5)
        _claim(manager, session=MCP_B, agent="B", seconds=60)
        clock.advance(120)  # B expired: no statement, "no" still the last
        assert self._status(manager).not_functional
        clock.advance(5)
        _claim(manager, session=MCP_A)
        clock.advance(5)
        _release(manager, session=MCP_A, functional=functional)
        assert self._status(manager) == CustodyStatus()

    def test_expired_after_a_no_release(self, manager, clock):
        """D018 decision 7: an end without a statement doesn't clear the
        acknowledgement, while the warning is about that end. Both badges:
        the last statement said no, and the last holder made none."""
        sbc = manager.get_sbc_by_name("pi-1")
        manager.update_sbc(sbc.id, custody_ack_required=True)
        _claim(manager, session=MCP_A, agent="A")
        clock.advance(5)
        _release(manager, session=MCP_A, functional="no")
        clock.advance(5)
        _acknowledged_claim(manager, MCP_B, "B", seconds=60)
        clock.advance(120)
        status = self._status(manager)
        assert status.no_statement and status.not_functional
        assert "B ended without a statement (expired)" in status.warning
        assert status.ack_pending is True
        self._same_warning_as_custody(manager)
        # Without the setting nothing is pending, the warning stays.
        manager.update_sbc(sbc.id, custody_ack_required=False)
        status = self._status(manager)
        assert status.ack_pending is False
        assert status.no_statement and status.not_functional

    def test_ends_stored_to_the_second(self, manager, clock):
        """Claims ended before v16 (times without a fraction)."""
        _claim(manager, session=MCP_A, agent="A")
        clock.advance(5)
        _release(manager, session=MCP_A, functional="no")
        clock.advance(5)
        _claim(manager, session=MCP_B, agent="B", seconds=60)
        clock.advance(300)  # B is past its deadline, unswept
        manager.db.execute(
            "UPDATE claims SET acquired_at = substr(acquired_at, 1, 19),"
            " expires_at = substr(expires_at, 1, 19),"
            " released_at = substr(released_at, 1, 19)"
        )
        rows = manager.db.execute("SELECT expires_at, released_at FROM claims")
        assert all("." not in str(v) for r in rows for v in r if v)
        status = self._status(manager)
        assert status.no_statement and status.not_functional
        assert "B ended without a statement (expired)" in status.warning
        self._same_warning_as_custody(manager)
        # B's end gone: A's release, to the second, is the last ended.
        manager.db.execute("DELETE FROM claims WHERE agent_name = 'B'")
        status = self._status(manager)
        assert status.not_functional and not status.no_statement
        self._same_warning_as_custody(manager)

    def test_warning_text_is_the_one_definition(self, manager, clock):
        """The badge's text is warning_text's, with no caller identity:
        the state cut as in a full block's warning."""
        _claim(manager, agent="A")
        clock.advance(5)
        _release(manager, functional="no", functional_state="x" * 500)
        row = manager.db.execute_one(
            "SELECT c.*, s.name AS sbc_name FROM claims c"
            " JOIN sbcs s ON s.id = c.sbc_id"
        )
        claim = Claim.from_row(row)
        status = self._status(manager)
        assert status.warning == warning_text(claim, claim.released_at, FULL_CAPS)
        assert len(status.warning) < 200
        self._same_warning_as_custody(manager)

    def test_a_few_queries_for_all_boards(self, manager, clock):
        for i in range(10):
            manager.create_sbc(name=f"b{i}")
            _claim(manager, sbc=f"b{i}", session=f"mcp-stdio:{i}-1")
            clock.advance(1)
            _release(manager, sbc=f"b{i}", session=f"mcp-stdio:{i}-1", functional="no")
        statements = []
        with manager.db.snapshot() as conn:
            conn.set_trace_callback(statements.append)
            try:
                found = manager.custody_status()
            finally:
                conn.set_trace_callback(None)
        assert sum(1 for s in found.values() if s.not_functional) == 10
        selects = [s for s in statements if s.lstrip().upper().startswith("SELECT")]
        assert len(selects) == 3, selects


class TestActionsByPeriodFuzz:
    """actions_by_period on random claims and rows: every row in exactly
    one period, in the right one."""

    def test_random_histories(self):
        import random

        from labctl.core.custody import Row, actions_by_period, select_claims

        rng = random.Random(87)
        now = timeutil.now()
        for _ in range(200):
            t = now - timedelta(days=2)
            claims = []
            for cid in range(1, rng.randint(0, 6) + 1):
                t += timedelta(seconds=rng.randint(1, 500))
                acquired = t
                t += timedelta(seconds=rng.randint(0, 500))
                last = cid == 6 or rng.random() < 0.15
                released = None if last and rng.random() < 0.5 else t
                claims.append(
                    Claim(
                        id=cid,
                        sbc_id=1,
                        agent_name=f"h{cid}",
                        session_id=f"mcp-stdio:{cid}-1",
                        session_kind="mcp-stdio",
                        acquired_at=acquired,
                        expires_at=t + timedelta(hours=1),
                        released_at=released,
                        custody_id=f"c{cid}",
                    )
                )
                if released is None:
                    break
            selection = select_claims(
                claims, [], None, since=None, now=now, retention_days=30
            )
            start = now - timedelta(days=2)
            rows = [
                Row(
                    actor=rng.choice(["cli:a", "cli:b"]),
                    at=start + timedelta(seconds=rng.randint(0, 4000)),
                    label=rng.choice(["power_on", "power_off"]),
                    via=rng.choice([None, "pi-2"]),
                )
                for _ in range(rng.randint(0, 12))
            ]
            periods = actions_by_period(rows, selection)
            expected = Counter((r.actor, r.via, r.label) for r in rows)
            got = Counter()
            for period in periods:
                got += _totals(period["actions"])
                assert period["actions"]
            assert got == expected
            # Newest first, and a "during" period is a holder's window.
            windows = {
                (timeutil.iso(c.acquired_at), timeutil.iso(selection.ends[c.id]))
                for c in claims
            }
            keys = [p["from"] or "" for p in periods]
            assert keys == sorted(keys, reverse=True)
            for period in periods:
                if period["during"]:
                    assert (period["from"], period["to"]) in windows


class TestMaxHolders:
    """get_custody(max_holders=N): the newest N holders only, built
    without the rest."""

    def _busy(self, m, clock, n=12):
        for i in range(n):
            s = f"mcp-stdio:{i}-1"
            _claim(m, session=s, custody=f"h{i}", agent=f"h{i}")
            m.record_change("pi-1", s, "software", f"change {i}")
            clock.advance(5)
            _act(m, "pi-1", "cli:eve", "power_on")  # during h{i}
            _release(m, session=s)
            clock.advance(5)
            if i % 3 == 0:
                _act(m, "pi-1", f"cli:u{i}", "power_off")  # between
            clock.advance(5)

    def _full(self, m, **kw):
        return m.get_custody("pi-1", None, full=True, board_history=True, **kw)

    def test_not_more_holders_than_the_bound_is_the_same_block(self, manager, clock):
        self._busy(manager, clock, n=6)
        assert self._full(manager, max_holders=6) == self._full(manager)
        assert self._full(manager, max_holders=50) == self._full(manager)

    def test_more_holders(self, manager, clock):
        self._busy(manager, clock, n=12)
        full = self._full(manager)
        bounded = self._full(manager, max_holders=4)
        assert bounded["holders_since"] == full["holders_since"][:4]
        assert bounded["holders_omitted"] == 8
        assert bounded["actions_since"] == full["actions_since"]
        oldest = bounded["holders_since"][-1]["acquired_at"]
        assert bounded["actions_by_period"] == [
            p
            for p in full["actions_by_period"]
            if p["from"] is not None and p["from"] >= oldest
        ]
        got = _period_totals(bounded) + _totals(bounded["actions_before_listed"])
        assert got == _totals(full["actions_since"])
        assert list(bounded)[:3] == [
            "activity_since_your_release",
            "baseline",
            "history_complete",
        ]
        assert list(bounded)[3:] == [
            "holders_since",
            "holders_omitted",
            "actions_since",
            "actions_by_period",
            "actions_before_listed",
            "last_fingerprint",
        ]
        for key in ("warning", "last_fingerprint", "history_complete"):
            assert bounded.get(key) == full.get(key)

    def test_only_the_listed_holders_are_built(self, manager, clock):
        self._busy(manager, clock, n=12)
        with patch.object(
            ResourceManager, "_custody_changes", wraps=manager._custody_changes
        ) as spy:
            self._full(manager, max_holders=3)
        [call] = spy.call_args_list
        assert len(call.args[0]) == 3

    def test_with_an_identity(self, manager, clock):
        self._busy(manager, clock, n=8)
        full = manager.get_custody("pi-1", "stranger", full=True)
        bounded = manager.get_custody("pi-1", "stranger", full=True, max_holders=2)
        assert bounded["holders_since"] == full["holders_since"][:2]
        assert bounded["actions_since"] == full["actions_since"]

    @pytest.mark.parametrize("bad", [0, -1, True, 2.0, "3"])
    def test_invalid(self, manager, bad):
        with pytest.raises(ValueError):
            self._full(manager, max_holders=bad)

    def test_full_only(self, manager):
        with pytest.raises(ValueError):
            manager.get_custody("pi-1", "me", max_holders=3)


def test_short_agent_name():
    from labctl.core.custody import WEB_AGENT_NAME_CAP, short_agent_name

    assert short_agent_name("agent") == "agent"
    assert short_agent_name(None) is None
    long = "a" * 290 + "-tail-1234"
    short = short_agent_name(long)
    assert len(short) < WEB_AGENT_NAME_CAP and "\u2026" in short
    assert short.endswith("1234")
