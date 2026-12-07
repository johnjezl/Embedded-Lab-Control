"""Device custody (#85): cases from the round-3 review, adapted, and the
fixes they led to (custody ids cut in the middle, own claims named as own
in every mode, the snapshot pinned per context, uploaded images' sha256,
separator characters, a statement that isn't a ReleaseStatement)."""

import json
import sqlite3
import threading
import time
from datetime import timedelta, timezone
from pathlib import Path

import pytest

from labctl.core import audit, timeutil
from labctl.core.custody import (
    CUSTODY_ACTIONS,
    CUSTODY_COMPACT_MAX_BYTES,
    CUSTODY_UNCHANGED_MAX_CHARS,
    compact_block,
)
from labctl.core.database import get_database
from labctl.core.manager import ResourceManager
from labctl.core.models import (
    Claim,
    ClaimNotFoundError,
    InvalidCustodyIdError,
    InvalidReleaseStatementError,
    PlugType,
    ReleaseReason,
    ReleaseStatement,
    cli_session_id,
    custody_key,
    validate_custody_id,
)

SCHEMA_V15 = Path(__file__).resolve().parents[1] / "fixtures" / "schema_v15.sql"
HTTP = "mcp-http:4242-1700000000:alice"


@pytest.fixture(autouse=True)
def _ctx():
    audit.set_context("internal", "internal")
    yield
    audit.set_context("internal", "internal")


@pytest.fixture
def m(tmp_path, clock):
    mgr = ResourceManager(get_database(tmp_path / "lab.db"))
    for n in ("pi-1", "pi-2", "pi-3"):
        mgr.create_sbc(name=n)
    return mgr


def claim(
    m,
    sbc="pi-1",
    session="mcp-stdio:1-1",
    kind="mcp-stdio",
    owner=None,
    custody=None,
    default=None,
    agent="agent",
    seconds=3600,
    reason="r",
):
    kw = {}
    if default is not None:
        kw["default_custody_id"] = default
    return m.claim_sbc(
        sbc_name=sbc,
        agent_name=agent,
        session_id=session,
        session_kind=kind,
        duration_seconds=seconds,
        reason=reason,
        owner=owner,
        custody_id=custody,
        **kw,
    )


def act(m, sbc, actor, action="power_cycle", result="ok", **details):
    board = m.get_sbc_by_name(sbc)
    with audit.activity_context(actor, actor.split(":", 1)[0]):
        audit.Target(m.db, board).record(action, result, **details)


# 1. Two MCP HTTP sessions under one API key ---------------------------------


class TestTwoHttpSessionsOneKey:
    def test_different_holders(self, m, clock):
        a, b = f"{HTTP}#sess-a", f"{HTTP}#sess-b"
        claim(m, session=HTTP, kind="mcp-http", owner="alice", default=a)
        clock.advance(5)
        m.release_claim("pi-1", HTTP, owner="alice")
        clock.advance(5)
        cb = claim(
            m, session=HTTP, kind="mcp-http", owner="alice", default=b, agent="b"
        )
        assert cb.custody_id == b
        clock.advance(5)
        m.release_claim(
            "pi-1", HTTP, owner="alice", statement=ReleaseStatement(summary="b did x")
        )
        clock.advance(5)
        blk = m.get_custody("pi-1", a, full=True)
        assert blk["activity_since_your_release"] is True
        assert [h["custody_id"] for h in blk["holders_since"]] == [b]
        assert blk["holders_since"][0]["statement"]["summary"] == "b did x"
        # Compact cuts the id in the middle: its tail tells B apart.
        (h,) = m.get_custody("pi-1", a)["holders_since"]
        assert h["custody_id"].endswith("alice#sess-b")
        assert m.get_custody("pi-1", b)["activity_since_your_release"] is False

    def test_b_action_without_claim_between_counts_for_a(self, m, clock):
        a = f"{HTTP}#sess-a"
        claim(m, session=HTTP, kind="mcp-http", owner="alice", default=a)
        clock.advance(5)
        m.release_claim("pi-1", HTTP, owner="alice")
        clock.advance(5)
        act(m, "pi-1", HTTP, "power_off")  # session B: same actor string
        blk = m.get_custody("pi-1", a, full=True)
        assert blk["activity_since_your_release"] is True
        assert blk["actions_since"] == [{"actor": HTTP, "counts": {"power_off": 1}}]

    def test_b_active_now_is_listed_for_a(self, m, clock):
        a, b = f"{HTTP}#a", f"{HTTP}#b"
        claim(m, session=HTTP, kind="mcp-http", owner="alice", default=a)
        clock.advance(5)
        m.release_claim("pi-1", HTTP, owner="alice")
        clock.advance(5)
        claim(m, session=HTTP, kind="mcp-http", owner="alice", default=b)
        blk = m.get_custody("pi-1", a)
        assert blk["holders_since"][0]["ended"] == "active"
        assert "note" not in blk["holders_since"][0]


# 2. Baseline past the prune horizon -----------------------------------------


class TestPruneHorizon:
    def test_baseline_pruned_by_sweep(self, m, clock):
        claim(m, custody="me")
        clock.advance(5)
        m.release_claim("pi-1", "mcp-stdio:1-1")
        clock.advance(31 * 86400)
        m.sweep_claims(grace_seconds=60, prune_after_days=30)
        assert m.db.execute_one("SELECT COUNT(*) FROM claims")[0] == 0
        blk = m.get_custody("pi-1", "me")
        assert blk["baseline"] is None
        assert blk["history_complete"] is False
        assert blk["activity_since_your_release"] is True

    def test_claims_kept_longer_than_activity(self, m, clock):
        claim(m, custody="me")
        clock.advance(5)
        m.release_claim("pi-1", "mcp-stdio:1-1")
        clock.advance(35 * 86400)
        m.sweep_claims(grace_seconds=60, prune_after_days=60)
        blk = m.get_custody("pi-1", "me", retention_days=60)
        assert blk["baseline"] is not None
        assert blk["history_complete"] is False
        assert blk["activity_since_your_release"] is True

    def test_exactly_at_horizon_is_complete(self, m, clock):
        claim(m, custody="me")
        clock.advance(5)
        m.release_claim("pi-1", "mcp-stdio:1-1")
        clock.advance(30 * 86400)
        assert m.get_custody("pi-1", "me")["history_complete"] is True
        clock.advance(0.001)
        assert m.get_custody("pi-1", "me")["history_complete"] is False


# 3. Shared hardware on another board ----------------------------------------


class TestSharedHardware:
    def test_flash_via_shared_sdwire_on_other_board(self, m, clock):
        sw = m.create_sdwire_device(name="sw", serial_number="sn")
        for n in ("pi-1", "pi-2"):
            m.assign_sdwire(m.get_sbc_by_name(n).id, sw.id)
        claim(m, custody="me")
        clock.advance(5)
        m.release_claim("pi-1", "mcp-stdio:1-1")
        clock.advance(5)
        act(m, "pi-2", "cli:eve", "flash_image", image="x.img")
        blk = m.get_custody("pi-1", "me")
        assert blk["activity_since_your_release"] is True
        assert blk["actions_since"] == [
            {"actor": "cli:eve", "counts": {"flash_image": 1}, "via": "pi-2"}
        ]

    def test_unrelated_board_not_counted(self, m, clock):
        claim(m, custody="me")
        clock.advance(5)
        m.release_claim("pi-1", "mcp-stdio:1-1")
        clock.advance(5)
        act(m, "pi-3", "cli:eve", "power_cycle")
        assert m.get_custody("pi-1", "me")["activity_since_your_release"] is False

    def test_holder_of_other_board_under_its_claim_counts(self, m, clock):
        for n in ("pi-1", "pi-2"):
            m.assign_power_plug(m.get_sbc_by_name(n).id, PlugType.KASA, "10.0.0.9", 1)
        claim(m, custody="me")
        clock.advance(5)
        m.release_claim("pi-1", "mcp-stdio:1-1")
        clock.advance(5)
        claim(m, sbc="pi-2", session="mcp-stdio:2-2", custody="other")
        act(m, "pi-2", "mcp-stdio:2-2", "power_off")
        blk = m.get_custody("pi-1", "me", full=True)
        assert blk["holders_since"] == []
        assert blk["actions_since"] == [
            {"actor": "mcp-stdio:2-2", "counts": {"power_off": 1}, "via": "pi-2"}
        ]


# 4. Expired claim with no statement -----------------------------------------


class TestExpiredNoStatement:
    def test_own_expired_unswept_warning_in_unchanged_block(self, m, clock):
        c = claim(m, custody="me", seconds=60)
        clock.advance(120)
        blk = m.get_custody("pi-1", "me")
        assert blk["activity_since_your_release"] is False
        assert blk["baseline"] == timeutil.iso(c.expires_at)
        assert "your last claim ended without a statement (expired)" in blk["warning"]
        assert len(json.dumps(blk)) < CUSTODY_UNCHANGED_MAX_CHARS

    def test_own_expired_then_own_action_after_deadline_counts(self, m, clock):
        claim(m, custody="me", seconds=60)
        clock.advance(61)
        act(m, "pi-1", "mcp-stdio:1-1", "power_off")
        blk = m.get_custody("pi-1", "me", full=True)
        assert blk["actions_since"] == [
            {"actor": "mcp-stdio:1-1", "counts": {"power_off": 1}}
        ]

    def test_others_expired_swept_then_reclaimed_by_me(self, m, clock):
        claim(m, custody="me")
        clock.advance(5)
        m.release_claim("pi-1", "mcp-stdio:1-1")
        clock.advance(5)
        claim(m, session="mcp-stdio:2-2", custody="bob", agent="bob", seconds=60)
        clock.advance(500)
        claim(m, custody="me", session="mcp-stdio:3-3")  # sweeps bob inline
        blk = m.get_custody("pi-1", "me")
        (h,) = blk["holders_since"]
        assert h["ended"] == "expired" and h["statement"] is None
        assert "ended without a statement (expired)" in blk["warning"]


# 5. Oversized statements -------------------------------------------------------


class TestOversized:
    def test_oversized_summary_refused(self, m, clock):
        claim(m)
        with pytest.raises(InvalidReleaseStatementError) as e:
            ReleaseStatement(summary="x" * 2049)
        assert e.value.field == "summary"
        assert m.get_active_claim("pi-1") is not None

    def test_mutated_fingerprint_rechecked_at_release(self, m, clock):
        claim(m)
        st = ReleaseStatement(fingerprint={"a": "b"})
        st.fingerprint.update({str(i): "v" for i in range(40)})
        with pytest.raises(InvalidReleaseStatementError):
            m.release_claim("pi-1", "mcp-stdio:1-1", statement=st)
        assert m.get_active_claim("pi-1") is not None

    def test_fingerprint_size_counts_escapes(self):
        with pytest.raises(InvalidReleaseStatementError):
            ReleaseStatement(fingerprint={"k": '"' * 1100})

    def test_summary_multibyte_boundary(self):
        assert ReleaseStatement(summary="€" * 682).summary  # 2046 bytes
        with pytest.raises(InvalidReleaseStatementError):
            ReleaseStatement(summary="€" * 683)  # 2049 bytes

    def test_oversized_custody_id_creates_no_claim(self, m, clock):
        with pytest.raises(InvalidCustodyIdError):
            claim(m, custody="x" * 129)
        assert m.get_active_claim("pi-1") is None
        assert m.db.execute_one("SELECT COUNT(*) FROM claims")[0] == 0

    @pytest.mark.parametrize(
        "ch", ["\u2028", "\u2029", "\u00a0", "\u3000", "\u2009", "\u3164"]
    )
    def test_invisible_or_line_breaking_custody_id_refused(self, ch):
        with pytest.raises(InvalidCustodyIdError, match="U\\+"):
            validate_custody_id(f"task{ch}1")
        with pytest.raises(InvalidCustodyIdError):
            custody_key(f"task{ch}1")

    def test_plain_space_inside_an_id_allowed(self):
        assert validate_custody_id(" task 1 ") == "task 1"
        assert custody_key("task 1") == "task 1"

    def test_release_with_plain_dict_statement(self, m, clock):
        claim(m)
        with pytest.raises(TypeError, match="ReleaseStatement or None, not dict"):
            m.release_claim("pi-1", "mcp-stdio:1-1", statement={"summary": "x"})
        assert m.get_active_claim("pi-1") is not None


# 6. Existing callers -------------------------------------------------------------


class TestExistingCallers:
    def test_positional_claim_and_release(self, m, clock):
        c = m.claim_sbc(
            "pi-1",
            "agent",
            "mcp-stdio:9-9",
            "mcp-stdio",
            60,
            "r",
            None,
            60,
            None,
            "fixed",
        )
        assert c.custody_id == "mcp-stdio:9-9"
        r = m.release_claim("pi-1", "mcp-stdio:9-9")
        assert r.release_reason == ReleaseReason.RELEASED
        assert r.release_functional == "unknown"

    def test_to_dict_keeps_old_keys(self, m, clock):
        c = claim(m)
        d = c.to_dict()
        for k in ("sbc_name", "agent_name", "session_kind", "reason", "hold"):
            assert k in d
        json.dumps(m.release_claim("pi-1", "mcp-stdio:1-1").to_dict())

    def test_force_release_unchanged(self, m, clock):
        claim(m)
        r = m.force_release_claim("pi-1", "need")
        assert r.release_reason == ReleaseReason.FORCE_RELEASED
        with pytest.raises(ClaimNotFoundError):
            m.force_release_claim("pi-1", "need")


# 7. Migration from a real v15 DB ------------------------------------------------


def _v15(tmp_path):
    p = tmp_path / "v15.db"
    c = sqlite3.connect(p)
    c.executescript(SCHEMA_V15.read_text())
    c.close()
    return p


class TestV15Migration:
    def _populate(self, path, now):
        c = sqlite3.connect(path)
        c.execute("INSERT INTO sbcs (name) VALUES ('pi')")
        rows = [
            ("john", "cli-john@lab", "cli", None, "released"),
            ("a", "mcp-http:1-1:alice", "mcp-http", "alice", "expired"),
            ("w", "web:bob", "web", "bob", "released"),
            ("w", "web:anonymous", "web", None, "force-released"),
            ("s", "mcp-stdio:5-5", "mcp-stdio", None, "session-lost"),
        ]
        for i, (agent, sess, kind, owner, why) in enumerate(rows):
            t = now - timedelta(hours=10 - i)
            c.execute(
                "INSERT INTO claims (sbc_id, agent_name, session_id, session_kind,"
                " owner, reason, duration_seconds, acquired_at, expires_at,"
                " released_at, release_reason, released_by) VALUES"
                " (1, ?, ?, ?, ?, 'r', 600, ?, ?, ?, ?, 'x')",
                (
                    agent,
                    sess,
                    kind,
                    owner,
                    timeutil.to_db(t),
                    timeutil.to_db(t + timedelta(minutes=10)),
                    timeutil.to_db_s(t + timedelta(minutes=5)),
                    why,
                ),
            )
        c.commit()
        c.close()

    def test_backfill_and_continuity(self, tmp_path, clock):
        path = _v15(tmp_path)
        self._populate(path, timeutil.now())
        m = ResourceManager(get_database(path))
        rows = m.db.execute(
            "SELECT session_id, custody_id, release_functional FROM claims ORDER BY id"
        )
        assert [(r[0], r[1], r[2]) for r in rows] == [
            ("cli-john@lab", "cli:john", "unknown"),
            ("mcp-http:1-1:alice", "mcp-http:1-1:alice", None),
            ("web:bob", "api:bob", "unknown"),
            ("web:anonymous", "api:anonymous", None),
            ("mcp-stdio:5-5", "mcp-stdio:5-5", None),
        ]
        assert m.db.execute_one("SELECT MAX(version) FROM schema_version")[0] == 16
        with audit.activity_context("cli:john", "cli"):
            c = m.claim_sbc("pi", "john", cli_session_id("john"), "cli", 60, "r")
        assert c.custody_id == "cli:john"
        blk = m.get_custody("pi", "cli:john", full=True)
        assert blk["baseline"] is not None
        assert [h["custody_id"] for h in blk["holders_since"]] == [
            "mcp-stdio:5-5",
            "api:anonymous",
            "api:bob",
            "mcp-http:1-1:alice",
        ]
        notes = {h["custody_id"]: h.get("note") for h in blk["holders_since"]}
        assert notes["mcp-http:1-1:alice"] == (
            "ended without a statement (expired); state unknown"
        )
        assert notes["api:bob"] is None
        with audit.activity_context("api:bob", "api"):
            m.release_claim("pi", cli_session_id("john"))
            c2 = m.claim_sbc("pi", "bob", "web:bob", "web", 60, "r", owner="bob")
        assert c2.custody_id == "api:bob"
        assert m.get_custody("pi", "api:bob")["baseline"] is not None

    def test_concurrent_upgrade_from_threads(self, tmp_path, clock):
        path = _v15(tmp_path)
        self._populate(path, timeutil.now())
        errors = []
        barrier = threading.Barrier(6)

        def up():
            try:
                barrier.wait()
                get_database(path)
            except Exception as e:  # noqa: BLE001
                errors.append(repr(e))

        ts = [threading.Thread(target=up) for _ in range(6)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        assert errors == []
        db = get_database(path)
        assert db.execute_one("SELECT MAX(version) FROM schema_version")[0] == 16
        assert (
            db.execute_one("SELECT COUNT(*) FROM claims WHERE custody_id IS NULL")[0]
            == 0
        )

    def test_check_rejects_bad_functional_after_upgrade(self, tmp_path, clock):
        path = _v15(tmp_path)
        db = get_database(path)
        db.execute_insert("INSERT INTO sbcs (name) VALUES ('pi')")
        with pytest.raises(sqlite3.IntegrityError):
            db.execute_insert(
                "INSERT INTO claims (sbc_id, agent_name, session_id, session_kind,"
                " reason, duration_seconds, expires_at, release_functional)"
                " VALUES (1,'a','s','cli','r',1,'2030-01-01','maybe')"
            )


# 8. Timestamp ties --------------------------------------------------------------


class TestTies:
    def test_other_actor_same_microsecond_as_release_counts(self, m, clock):
        claim(m, custody="me")
        clock.advance(5)
        m.release_claim("pi-1", "mcp-stdio:1-1")
        act(m, "pi-1", "cli:eve", "power_on")
        assert m.get_custody("pi-1", "me")["activity_since_your_release"] is True

    def test_claim_release_reclaim_same_instant(self, m, clock):
        claim(m, custody="me")
        m.release_claim("pi-1", "mcp-stdio:1-1")
        claim(m, session="mcp-stdio:2-2", custody="bob")
        m.release_claim("pi-1", "mcp-stdio:2-2")
        blk = m.get_custody("pi-1", "me")
        assert [h["custody_id"] for h in blk["holders_since"]] == ["bob"]

    def test_bob_action_in_same_ms_as_his_claim_is_his(self, m, clock):
        claim(m, custody="me")
        clock.advance(5)
        m.release_claim("pi-1", "mcp-stdio:1-1")
        clock.advance(5)
        claim(m, session="mcp-stdio:2-2", custody="bob")
        act(m, "pi-1", "mcp-stdio:2-2", "power_on")
        blk = m.get_custody("pi-1", "me", full=True)
        assert blk["actions_since"] == []


# 9. Compact size worst cases -------------------------------------------------


class TestCompactWorst:
    T = timeutil.from_db("2026-12-06 12:00:00.123456")

    def _claim(self, i, fill):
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
        holders = [self._claim(i, fill) for i in range(40, 0, -1)]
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
        blk = compact_block(
            head, holders[0], ends, holders, actions, holders[0].release_fingerprint
        )
        size = len(json.dumps(blk, separators=(",", ":")).encode())
        assert size <= CUSTODY_COMPACT_MAX_BYTES, (size, blk)
        assert len(blk["holders_since"][0]["observed"]["relays"]) == 2


# 10. Since mode -----------------------------------------------------------------


class TestSince:
    def test_since_with_offset_and_inside_holders_claim(self, m, clock):
        claim(m, session="mcp-stdio:2-2", custody="bob")
        clock.advance(100)
        mid = timeutil.now() - timedelta(seconds=50)
        clock.advance(10)
        m.release_claim("pi-1", "mcp-stdio:2-2")
        since = mid.astimezone(timezone(timedelta(hours=2))).isoformat()
        blk = m.get_custody("pi-1", "me", since=since)
        assert [h["custody_id"] for h in blk["holders_since"]] == ["bob"]
        assert blk["baseline"] == timeutil.iso(mid)

    def test_since_future_is_no_activity(self, m, clock):
        act(m, "pi-1", "cli:eve", "power_on")
        blk = m.get_custody("pi-1", "me", since=timeutil.now() + timedelta(days=1))
        assert blk["activity_since_your_release"] is False

    @pytest.mark.parametrize("bad", ["yesterday", 12345, "", "2026-13-01"])
    def test_bad_since(self, m, bad):
        with pytest.raises(ValueError):
            m.get_custody("pi-1", "me", since=bad)


# 11. Claims disabled -----------------------------------------------------------


class TestClaimsDisabled:
    def test_no_claims_actions_only(self, m, clock):
        t0 = timeutil.now()
        clock.advance(5)
        act(m, "pi-1", "cli:eve", "sdwire_to_dut")
        blk = m.get_custody("pi-1", "cli:eve", since=t0)
        assert blk["holders_since"] == []
        assert blk["actions_since"][0]["counts"] == {"sdwire_to_dut": 1}
        assert m.get_custody("pi-1", "cli:eve")["history_complete"] is False


# 12. Snapshot concurrency ------------------------------------------------------


class TestSnapshotConcurrency:
    def test_other_thread_writes_while_snapshot_open(self, m):
        db = m.db
        opened, written = threading.Event(), threading.Event()
        seen = {}

        def reader():
            with db.snapshot():
                seen["before"] = db.execute_one("SELECT COUNT(*) FROM sbcs")[0]
                opened.set()
                written.wait(10)
                seen["after"] = db.execute_one("SELECT COUNT(*) FROM sbcs")[0]

        t = threading.Thread(target=reader)
        t.start()
        assert opened.wait(10)
        m.create_sbc(name="pi-9")  # same Database, other thread
        written.set()
        t.join(10)
        assert seen == {"before": 3, "after": 3}
        assert db.execute_one("SELECT COUNT(*) FROM sbcs")[0] == 4

    def test_snapshot_while_other_thread_holds_write_lock(self, m):
        db = m.db
        locked, done = threading.Event(), threading.Event()

        def writer():
            with db.connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("UPDATE sbcs SET status = 'x'")
                locked.set()
                done.wait(10)

        t = threading.Thread(target=writer)
        t.start()
        assert locked.wait(10)
        start = time.monotonic()
        blk = m.get_custody("pi-1", "me")
        assert time.monotonic() - start < 2
        assert blk["history_complete"] is False
        done.set()
        t.join(10)

    def test_exception_inside_snapshot_unpins(self, m):
        with pytest.raises(RuntimeError):
            with m.db.snapshot():
                raise RuntimeError("boom")
        m.create_sbc(name="pi-x")

    def test_many_threads_custody_and_writes(self, m, clock):
        claim(m, custody="me")
        m.release_claim("pi-1", "mcp-stdio:1-1")
        errs = []

        def reader():
            try:
                for _ in range(20):
                    m.get_custody("pi-1", "me", full=True)
            except Exception as e:  # noqa: BLE001
                errs.append(repr(e))

        def writer(i):
            try:
                for _ in range(20):
                    act(m, "pi-1", f"cli:w{i}", "power_on")
            except Exception as e:  # noqa: BLE001
                errs.append(repr(e))

        ts = [threading.Thread(target=reader) for _ in range(4)]
        ts += [threading.Thread(target=writer, args=(i,)) for i in range(3)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(60)
        assert errs == []

    def test_snapshot_pin_is_not_shared_across_asyncio_tasks(self, m):
        """A snapshot held across an await: another task on the same thread
        writes through the same Database. The write succeeds (it doesn't
        land on the read-only snapshot connection), and the snapshot
        doesn't see it."""
        import asyncio

        seen = {}

        async def main():
            gate, written = asyncio.Event(), asyncio.Event()

            async def snap():
                with m.db.snapshot():
                    seen["before"] = m.db.execute_one("SELECT COUNT(*) FROM sbcs")[0]
                    gate.set()
                    await written.wait()
                    seen["after"] = m.db.execute_one("SELECT COUNT(*) FROM sbcs")[0]

            async def write():
                await gate.wait()
                m.create_sbc(name="pi-async")
                written.set()

            await asyncio.gather(snap(), write())

        asyncio.run(main())
        assert seen == {"before": 3, "after": 3}
        assert m.get_sbc_by_name("pi-async") is not None


# 13. Misc --------------------------------------------------------------------


class TestMisc:
    def test_rename_after_baseline_counts_and_lookup_by_new_name(self, m, clock):
        claim(m, custody="me")
        clock.advance(5)
        m.release_claim("pi-1", "mcp-stdio:1-1")
        clock.advance(5)
        with audit.activity_context("cli:eve", "cli"):
            m.update_sbc(m.get_sbc_by_name("pi-1").id, name="pi-renamed")
        blk = m.get_custody("pi-renamed", "me", full=True)
        assert blk["baseline"] is not None
        assert blk["actions_since"] == [
            {"actor": "cli:eve", "counts": {"update_sbc": 1}}
        ]

    def test_performance_many_rows(self, m, clock):
        base = timeutil.now() - timedelta(days=10)
        rows = [
            (
                "serial_send",
                "sbc",
                2,
                "pi-2",
                timeutil.to_db_ms(base + timedelta(seconds=i)),
                "cli:x",
                "cli",
                "ok",
            )
            for i in range(60000)
        ]
        with m.db.connect() as conn:
            conn.executemany(
                "INSERT INTO audit_log (action, entity_type, entity_id,"
                " entity_name, logged_at, actor, source, result)"
                " VALUES (?,?,?,?,?,?,?,?)",
                rows,
            )
        start = time.monotonic()
        m.get_custody("pi-1", "nobody")
        elapsed = time.monotonic() - start
        assert elapsed < 2.0, elapsed  # well under a second on the lab host

    def test_custody_id_whitespace_variant_same_holder(self, m, clock):
        claim(m, custody="  me  ")
        m.release_claim("pi-1", "mcp-stdio:1-1")
        assert m.get_custody("pi-1", " me ")["baseline"] is not None


# 14. Round-3 fixes ---------------------------------------------------------------


class TestCompactIdsStayDistinct:
    """Compact cuts a custody id or actor in the middle: the tail tells
    them apart (the MCP connection, the user)."""

    BASE = "mcp-http:123456-1765000000:alice"

    def test_default_ids_differing_in_the_tail(self, m, clock):
        ids = [f"{self.BASE}#{'0' * 31}{i}" for i in range(3)]
        claim(m, default="me-id")
        m.release_claim("pi-1", "mcp-stdio:1-1")
        for i, cid in enumerate(ids):
            clock.advance(5)
            s = f"mcp-stdio:{i + 2}-1"
            claim(m, session=s, default=cid, agent="claude")
            m.release_claim("pi-1", s)
        blk = m.get_custody("pi-1", "me-id")
        shown = [h["custody_id"] for h in blk["holders_since"]]
        assert len(set(shown)) == 3, shown
        assert [c[-1] for c in shown] == ["2", "1", "0"]

    def test_actors_differing_in_the_user(self, m, clock):
        claim(m, custody="me")
        m.release_claim("pi-1", "mcp-stdio:1-1")
        clock.advance(5)
        users = ["team-lab-automation-bot-1", "team-lab-automation-bot-2"]
        for user in users:
            act(m, "pi-1", f"mcp-http:123456-1765000000:{user}", "power_on")
        actors = [a["actor"] for a in m.get_custody("pi-1", "me")["actions_since"]]
        assert len(set(actors)) == 2
        assert [a[-5:] for a in actors] == ["bot-1", "bot-2"]


class TestOwnClaimNamedInEveryMode:
    def test_own_expired_with_activity(self, m, clock):
        claim(m, custody="me", seconds=60, agent="me-bot")
        clock.advance(120)
        act(m, "pi-1", "cli:eve")
        for full in (False, True):
            blk = m.get_custody("pi-1", "me", full=full)
            assert blk["activity_since_your_release"] is True
            assert blk["warning"] == (
                "your last claim ended without a statement (expired); " "state unknown"
            )

    def test_own_not_functional_with_activity(self, m, clock):
        claim(m, custody="me", agent="me-bot")
        m.release_claim(
            "pi-1",
            "mcp-stdio:1-1",
            statement=ReleaseStatement(functional="no", functional_state="no boot"),
        )
        clock.advance(5)
        act(m, "pi-1", "cli:eve")
        for full in (False, True):
            blk = m.get_custody("pi-1", "me", full=full)
            assert blk["warning"] == "you released it as not functional: no boot"

    def test_someone_elses_is_named(self, m, clock):
        claim(m, custody="me")
        m.release_claim("pi-1", "mcp-stdio:1-1")
        clock.advance(5)
        claim(m, session="mcp-stdio:2-2", custody="bob", agent="bob", seconds=60)
        clock.advance(120)
        for full in (False, True):
            blk = m.get_custody("pi-1", "me", full=full)
            assert blk["warning"].startswith("last holder bob ended")


class TestUploadedImageSha256:
    """image_flashed.sha256 comes from the images table (uploads, D014)
    when the flash didn't record one."""

    def _upload(self, m, name, sha, at):
        m.db.execute_insert(
            "INSERT INTO images (name, uploaded_by, size, sha256, uploaded_at)"
            " VALUES (?, 'alice', 1, ?, ?)",
            (name, sha, timeutil.to_db_s(at)),
        )

    def _flashed(self, m, image):
        act(m, "pi-1", "cli:eve", "flash_image", image=image)
        sbc = m.get_sbc_by_name("pi-1")
        return m.observed_state(sbc)["image_flashed"]

    def test_uploaded_image(self, m, clock):
        self._upload(m, "os.img", "ab" * 32, timeutil.now())
        clock.advance(0.5)  # same second as the upload
        assert self._flashed(m, "os.img")["sha256"] == "ab" * 32

    def test_unknown_image(self, m, clock):
        self._upload(m, "os.img", "ab" * 32, timeutil.now())
        clock.advance(5)
        flashed = self._flashed(m, "other.img")
        assert flashed["image"] == "other.img" and flashed["sha256"] is None

    def test_replaced_after_the_flash(self, m, clock):
        """The upload on record is newer than the flash: the flashed file
        may have differed, so its hash is unknown."""
        self._upload(m, "os.img", "ab" * 32, timeutil.now() + timedelta(seconds=10))
        assert self._flashed(m, "os.img")["sha256"] is None

    def test_recorded_hash_wins(self, m, clock):
        self._upload(m, "os.img", "ab" * 32, timeutil.now())
        clock.advance(5)
        act(m, "pi-1", "cli:eve", "flash_image", image="os.img", sha256="cd" * 32)
        flashed = m.observed_state(m.get_sbc_by_name("pi-1"))["image_flashed"]
        assert flashed["sha256"] == "cd" * 32


class TestDefaultIds:
    def test_huge_default_custody_id_round_trips(self, m, clock):
        d = "mcp-http:1-1:" + "u" * 5000 + "#abc"
        c = claim(m, default=d)
        assert c.custody_id == d
        m.release_claim("pi-1", "mcp-stdio:1-1")
        assert m.get_custody("pi-1", d)["activity_since_your_release"] is False
