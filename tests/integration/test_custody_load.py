"""Device custody (#84) under load: concurrent claims and releases, a
large activity log (the query stays on its indexes), schema guards and
``since`` edges."""

import json
import sqlite3
import threading
import time
from datetime import timedelta
from unittest.mock import patch

import pytest

from labctl.core import audit, timeutil
from labctl.core.database import get_database
from labctl.core.manager import ResourceManager
from labctl.core.models import (
    ClaimConflict,
    ClaimNotFoundError,
    NotClaimantError,
    ReleaseStatement,
)


@pytest.fixture
def m(tmp_path):
    mgr = ResourceManager(get_database(tmp_path / "c.db"))
    mgr.create_sbc(name="a")
    mgr.create_sbc(name="b")
    return mgr


class TestReleaseRace:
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


class TestLargeAuditLog:
    def test_get_custody_fast_and_indexed(self, tmp_path):
        path = tmp_path / "big.db"
        m = ResourceManager(get_database(path))
        target = m.create_sbc(name="target")
        for i in range(200):
            m.create_sbc(name=f"b{i:03d}")
        now = timeutil.now()
        conn = sqlite3.connect(path)
        rows = []
        actions = ["power_cycle", "power_on", "serial_send", "update"]
        for i in range(200_000):
            sbc_id = 2 + (i % 200)
            t = now - timedelta(seconds=i * 6)
            rows.append(
                (
                    actions[i % 4],
                    "sbc",
                    sbc_id,
                    f"b{sbc_id - 2:03d}",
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
                blk = m.get_custody("target", "me")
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
        blk = m.get_custody("target", "stranger", full=True)
        elapsed2 = time.perf_counter() - t0
        assert elapsed2 < 10, elapsed2
        assert blk["history_complete"] is False


class TestPreV16CodeAgainstV16:
    def test_older_code_refuses(self, tmp_path):
        from labctl.core import database
        from labctl.core.database import Database, SchemaTooNewError

        path = tmp_path / "v16.db"
        Database(path).initialize()
        with patch.object(database, "SCHEMA_VERSION", 15):
            with pytest.raises(SchemaTooNewError):
                Database(path).initialize()


class TestSinceEdge:
    def test_naive_since_is_utc(self, m):
        m.claim_sbc("a", "x", "s", "mcp-stdio", 600, "r", custody_id="me")
        m.release_claim("a", "s")
        blk = m.get_custody("a", "me", since="2000-01-01T00:00:00")
        assert blk["history_complete"] is False

    def test_since_future(self, m):
        m.claim_sbc("a", "x", "s", "mcp-stdio", 600, "r", custody_id="other")
        blk = m.get_custody("a", "me", since="2999-01-01T00:00:00Z")
        # Someone holds the board right now; that must still be activity.
        assert blk["activity_since_your_release"] is True, blk
