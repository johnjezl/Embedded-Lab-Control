"""Stored power samples: window math, storage, watches, the poller's
heartbeat, and the power_samples / power_watch results (#94 part 2)."""

import json
import os
import re
from datetime import datetime, timedelta, timezone

import pytest

from labctl.core import timeutil
from labctl.power.base import PowerReading
from labctl.power.samples import (
    MAX_WINDOW,
    InvalidWindowError,
    NoPollerError,
    Sample,
    add_watch,
    clear_heartbeat,
    fetch_samples,
    insert_samples,
    max_gap_seconds,
    other_poller_running,
    parse_window,
    points,
    poller_status,
    prune_samples,
    sbc_watch,
    sbc_window,
    stop_watches,
    summarize,
    watch_ends,
    watched_sbc_ids,
    write_heartbeat,
)

T0 = datetime(2026, 12, 8, 12, 0, 0, tzinfo=timezone.utc)


def at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


def reading(seconds: float, watts: float, on=True) -> PowerReading:
    return PowerReading(
        watts=watts,
        volts=120.0,
        amps=watts / 120.0,
        measured_at=at(seconds),
        outlet_on=on,
    )


def series(*points_):
    return [Sample(measured_at=at(t), watts=w) for t, w in points_]


class TestSummarize:
    def test_constant_power_over_a_fully_covered_window(self):
        samples = series(*[(t, 10.0) for t in range(0, 11)])

        s = summarize(samples, at(0), at(10), max_gap=3.0)

        assert s["energy_joules"] == 100.0
        assert s["mean_watts"] == 10.0
        assert s["coverage"] == 1.0
        assert s["gap_count"] == 0
        assert s["sample_count"] == 11

    def test_power_changes_linearly_between_readings(self):
        s = summarize(series((0, 0.0), (2, 20.0)), at(0), at(2), max_gap=3.0)

        assert s["energy_joules"] == 20.0  # a triangle: 2 s x 20 W / 2
        assert s["mean_watts"] == 10.0

    def test_edges_are_carried_by_readings_outside_the_window(self):
        """One reading before and one after: the window's edges are
        interpolated, so the window is fully covered."""
        samples = series((-1, 0.0), (1, 20.0), (3, 20.0))

        s = summarize(samples, at(0), at(2), max_gap=3.0)

        # 0..1: 10 -> 20 W (15 J); 1..2: 20 W (20 J)
        assert s["energy_joules"] == 35.0
        assert s["coverage"] == 1.0
        assert s["sample_count"] == 1
        assert s["min_watts"] == s["max_watts"] == 20.0

    def test_a_long_gap_is_not_covered(self):
        samples = series((0, 10.0), (1, 10.0), (10, 10.0), (11, 10.0))

        s = summarize(samples, at(0), at(11), max_gap=3.0)

        assert s["energy_joules"] == 20.0  # only 0..1 and 10..11
        assert s["mean_watts"] == 10.0
        assert s["covered_seconds"] == 2.0
        assert s["coverage"] == round(2 / 11, 4)
        assert s["gap_count"] == 1
        assert s["gaps"][0] == {
            "start": timeutil.iso(at(1)),
            "end": timeutil.iso(at(10)),
            "seconds": 9.0,
        }
        assert s["longest_gap_seconds"] == 9.0

    def test_no_readings(self):
        s = summarize([], at(0), at(10), max_gap=3.0)

        assert s["energy_joules"] is None
        assert s["mean_watts"] is None
        assert s["coverage"] == 0.0
        assert s["sample_count"] == 0
        assert s["gaps"] == [
            {"start": timeutil.iso(at(0)), "end": timeutil.iso(at(10)), "seconds": 10.0}
        ]

    def test_one_reading_covers_nothing(self):
        s = summarize(series((5, 10.0)), at(0), at(10), max_gap=3.0)

        assert s["sample_count"] == 1
        assert s["energy_joules"] is None
        assert s["coverage"] == 0.0

    def test_gaps_at_both_ends_listed_longest_first(self):
        samples = series((2, 5.0), (3, 5.0))

        s = summarize(samples, at(0), at(10), max_gap=3.0)

        assert [g["seconds"] for g in s["gaps"]] == [7.0, 2.0]

    def test_max_gap_follows_the_baseline_interval(self):
        assert max_gap_seconds(5.0) == 15.0
        assert max_gap_seconds(0.1) == 2.0


class TestPoints:
    def test_all_readings_under_the_limit(self):
        pts, bucket = points(series((0, 1.0), (1, 2.0)), at(0), at(2), limit=10)

        assert bucket is None
        assert pts == [
            {"at": timeutil.iso(at(0)), "watts": 1.0},
            {"at": timeutil.iso(at(1)), "watts": 2.0},
        ]

    def test_averaged_into_buckets_over_the_limit(self):
        samples = series(*[(t, float(t)) for t in range(10)])

        pts, bucket = points(samples, at(0), at(10), limit=2)

        assert bucket == 5.0
        assert pts == [
            {"at": timeutil.iso(at(0)), "watts": 2.0},
            {"at": timeutil.iso(at(5)), "watts": 7.0},
        ]

    def test_readings_outside_the_window_are_left_out(self):
        pts, _ = points(series((-1, 9.0), (1, 1.0), (3, 9.0)), at(0), at(2), 10)

        assert [p["watts"] for p in pts] == [1.0]


class TestParseWindow:
    NOW = at(3600)

    def test_until_defaults_to_now(self):
        start, end, clipped = parse_window(timeutil.iso(at(0)), None, self.NOW)

        assert (start, end, clipped) == (at(0), self.NOW, False)

    def test_offsets_and_z_and_naive_utc(self):
        start, _, _ = parse_window("2026-12-08T07:00:00-05:00", None, self.NOW)
        assert start == at(0)
        start, _, _ = parse_window("2026-12-08 12:00:00", None, self.NOW)
        assert start == at(0)

    def test_a_future_until_is_clipped_to_now(self):
        _, end, clipped = parse_window(
            timeutil.iso(at(0)), timeutil.iso(at(7200)), self.NOW
        )

        assert end == self.NOW
        assert clipped is True

    @pytest.mark.parametrize(
        "since, until, match",
        [
            (None, None, "since is required"),
            ("yesterday", None, "isn't an ISO-8601 time"),
            ("2026-12-08T12:00:00Z", "soon", "isn't an ISO-8601 time"),
            ("2026-12-08T12:10:00Z", "2026-12-08T12:00:00Z", "after since"),
            ("2026-12-08T14:00:00Z", None, "before labctl's time now"),
        ],
    )
    def test_invalid(self, since, until, match):
        with pytest.raises(InvalidWindowError, match=match):
            parse_window(since, until, self.NOW)

    def test_longer_than_the_most(self):
        with pytest.raises(InvalidWindowError, match="longer than 7 days"):
            parse_window(
                timeutil.iso(self.NOW - MAX_WINDOW - timedelta(seconds=1)),
                None,
                self.NOW,
            )


@pytest.fixture
def manager(tmp_path):
    from labctl.core.manager import get_manager
    from labctl.core.models import PlugType

    m = get_manager(tmp_path / "labctl.db")
    for name, index in (("pi-a", 3), ("pi-b", 3), ("pi-c", 4), ("bare", None)):
        sbc = m.create_sbc(name)
        if index is not None:
            m.assign_power_plug(sbc.id, PlugType.KASA, "192.168.4.140", index)
    return m


def sbc(manager, name):
    return manager.get_sbc_by_name(name)


class TestStorage:
    def test_fetch_includes_one_reading_each_side(self, manager):
        a = sbc(manager, "pi-a")
        insert_samples(manager.db, [(a.id, reading(t, float(t))) for t in range(10)])

        got = fetch_samples(manager.db, a.id, at(3), at(5))

        assert [s.watts for s in got] == [2.0, 3.0, 4.0, 5.0, 6.0]
        assert got[0].outlet_on is True
        assert got[0].volts == 120.0

    def test_samples_are_per_board(self, manager):
        a, c = sbc(manager, "pi-a"), sbc(manager, "pi-c")
        insert_samples(manager.db, [(a.id, reading(1, 5.0)), (c.id, reading(1, 9.0))])

        assert [s.watts for s in fetch_samples(manager.db, c.id, at(0), at(2))] == [9.0]

    def test_outlet_state_unknown_is_kept(self, manager):
        a = sbc(manager, "pi-a")
        insert_samples(manager.db, [(a.id, reading(1, 5.0, on=None))])

        assert fetch_samples(manager.db, a.id, at(0), at(2))[0].outlet_on is None

    def test_prune_deletes_old_samples_and_ended_watches(self, manager):
        a = sbc(manager, "pi-a")
        now = at(10 * 86400)
        insert_samples(
            manager.db,
            [(a.id, reading(0, 1.0)), (a.id, reading(9 * 86400, 2.0))],
        )
        add_watch(manager.db, a.id, 1, "r", now=at(0))

        assert prune_samples(manager.db, 7, now=now) == 1
        left = fetch_samples(manager.db, a.id, at(0), now)
        assert [s.watts for s in left] == [2.0]
        assert (
            manager.db.execute_one("SELECT COUNT(*) AS n FROM power_watches")["n"] == 0
        )

    def test_prune_keeps_everything_with_zero(self, manager):
        a = sbc(manager, "pi-a")
        insert_samples(manager.db, [(a.id, reading(0, 1.0))])

        assert prune_samples(manager.db, 0, now=at(1e8)) == 0

    def test_a_deleted_boards_reading_is_skipped_not_the_batch(self, manager):
        """#107 review: a reading buffered for a board deleted meanwhile
        mustn't fail the batch (the foreign key) for every board."""
        a, c = sbc(manager, "pi-a"), sbc(manager, "pi-c")
        gone = a.id
        manager.delete_sbc(a.id)

        stored = insert_samples(
            manager.db, [(gone, reading(1, 5.0)), (c.id, reading(1, 9.0))]
        )

        assert stored == 1
        assert [s.watts for s in fetch_samples(manager.db, c.id, at(0), at(2))] == [9.0]

    def test_samples_go_with_their_board(self, manager):
        a = sbc(manager, "pi-a")
        insert_samples(manager.db, [(a.id, reading(0, 1.0))])

        manager.delete_sbc(a.id)

        assert (
            manager.db.execute_one("SELECT COUNT(*) AS n FROM power_samples")["n"] == 0
        )


class TestHeartbeat:
    def test_no_heartbeat_is_not_running(self, manager):
        assert poller_status(manager.db)["running"] is False

    def test_fresh_and_stale(self, manager):
        write_heartbeat(
            manager.db, at(0), {"boards": {"pi-a": {"state": "x"}}}, now=at(0)
        )

        fresh = poller_status(manager.db, now=at(10))
        stale = poller_status(manager.db, now=at(31))

        assert fresh["running"] is True
        assert fresh["status"]["boards"]["pi-a"] == {"state": "x"}
        assert fresh["pid"] == os.getpid()
        assert stale["running"] is False
        assert stale["heartbeat_at"] == timeutil.iso(at(0))

    def test_clear_removes_only_this_process_heartbeat(self, manager):
        write_heartbeat(manager.db, at(0), {})
        clear_heartbeat(manager.db)
        assert poller_status(manager.db)["heartbeat_at"] is None

        write_heartbeat(manager.db, at(0), {})
        manager.db.execute("UPDATE power_poller SET instance = 'other'")
        clear_heartbeat(manager.db)
        assert poller_status(manager.db)["heartbeat_at"] is not None

    def test_other_poller(self, manager):
        write_heartbeat(manager.db, timeutil.now(), {})
        assert other_poller_running(manager.db) is None  # this process

        manager.db.execute(
            "UPDATE power_poller SET instance = 'other', hostname = 'elsewhere'"
        )
        assert other_poller_running(manager.db) == f"elsewhere pid {os.getpid()}"

    def test_claim_when_free_stale_or_own(self, manager):
        from labctl.power.samples import claim_heartbeat

        assert claim_heartbeat(manager.db, at(0), {}, now=at(0))  # absent
        assert claim_heartbeat(manager.db, at(0), {}, now=at(1))  # own
        manager.db.execute(
            "UPDATE power_poller SET instance = 'other', hostname = 'elsewhere'"
        )
        assert not claim_heartbeat(manager.db, at(0), {}, now=at(10))  # fresh
        assert claim_heartbeat(manager.db, at(0), {}, now=at(40))  # stale
        assert poller_status(manager.db, now=at(40))["hostname"] != "elsewhere"

    def test_claim_is_refused_while_another_holds_it(self, manager):
        """Two pollers starting together: the second claim loses."""
        from labctl.power.samples import claim_heartbeat

        write_heartbeat(manager.db, timeutil.now(), {"boards": {"x": {}}})
        manager.db.execute(
            "UPDATE power_poller SET instance = 'other', hostname = 'elsewhere'"
        )

        assert not claim_heartbeat(manager.db, timeutil.now(), {})
        row = manager.db.execute_one("SELECT hostname, status_json FROM power_poller")
        assert row["hostname"] == "elsewhere"  # untouched
        assert "x" in row["status_json"]

    def test_a_fresh_heartbeat_is_respected_whatever_its_pid(self, manager):
        """#107 review: a pid that looks dead from here may be alive in
        another pid namespace (a container with the host's name): a fresh
        heartbeat of another instance is never taken over."""
        import subprocess
        import sys

        from labctl.power.samples import claim_heartbeat

        done = subprocess.run(
            [sys.executable, "-c", "import os; print(os.getpid())"],
            capture_output=True,
            text=True,
            check=True,
        )
        write_heartbeat(manager.db, timeutil.now(), {}, instance="container")
        manager.db.execute("UPDATE power_poller SET pid = ?", (int(done.stdout),))

        assert other_poller_running(manager.db) is not None
        assert not claim_heartbeat(manager.db, timeutil.now(), {})

    def test_the_same_pid_in_another_instance_is_not_this_poller(self, manager):
        from labctl.power.samples import claim_heartbeat

        write_heartbeat(manager.db, timeutil.now(), {}, instance="other-ns")

        assert poller_status(manager.db)["pid"] == os.getpid()
        assert other_poller_running(manager.db) is not None
        assert not claim_heartbeat(manager.db, timeutil.now(), {})


class TestWatches:
    def test_stop_ends_only_the_callers_watches(self, manager):
        """#107 review: power_watch(0) isn't claim-gated, so it mustn't end
        another agent's benchmark watch."""
        b = sbc(manager, "pi-a")
        add_watch(manager.db, b.id, 30, "agent-a")
        add_watch(manager.db, b.id, 10, "agent-b")

        assert stop_watches(manager.db, b.id, requested_by="agent-b") == 1
        assert watched_sbc_ids(manager.db) == {b.id}
        assert stop_watches(manager.db, b.id) == 1  # all
        assert watched_sbc_ids(manager.db) == set()

    def test_add_stop_and_list(self, manager):
        a, c = sbc(manager, "pi-a"), sbc(manager, "pi-c")
        ends = add_watch(manager.db, a.id, 10, "r", now=at(0))

        assert ends == at(600)
        assert watched_sbc_ids(manager.db, now=at(1)) == {a.id}
        assert watched_sbc_ids(manager.db, now=at(601)) == set()
        assert watch_ends(manager.db, c.id, now=at(1)) is None

        assert stop_watches(manager.db, a.id, now=at(5)) == 1
        assert watched_sbc_ids(manager.db, now=at(6)) == set()

    def test_a_longer_watch_already_running_is_kept(self, manager):
        a = sbc(manager, "pi-a")
        add_watch(manager.db, a.id, 60, "r", now=at(0))

        assert add_watch(manager.db, a.id, 1, "r", now=at(10)) == at(3600)


class TestSbcWindow:
    def window(self, manager, name="pi-a", **kw):
        now = timeutil.now()
        return sbc_window(
            manager,
            sbc(manager, name),
            kw.pop("since", timeutil.iso(now - timedelta(seconds=10))),
            kw.pop("until", None),
            sample_interval_seconds=5.0,
            **kw,
        )

    def fill(self, manager, name="pi-a", watts=6.0):
        """Readings every second for the last 11 s; returns the newest's
        time."""
        now = timeutil.now()
        b = sbc(manager, name)
        insert_samples(
            manager.db,
            [
                (b.id, PowerReading(watts, 120.0, 0.05, now - timedelta(seconds=s)))
                for s in range(0, 12)
            ],
        )
        return now

    def test_no_poller_and_no_readings(self, manager):
        with pytest.raises(NoPollerError, match="no power poller running"):
            self.window(manager)

    def test_readings_without_a_poller_warn(self, manager):
        self.fill(manager)

        result = self.window(manager)

        assert result["poller"]["running"] is False
        assert "no power poller running" in result["warning"]
        assert result["mean_watts"] == 6.0

    def test_running_poller_and_readings(self, manager):
        newest = self.fill(manager)
        write_heartbeat(
            manager.db,
            timeutil.now(),
            {"boards": {"pi-a": {"state": "sampling", "rate_hz": 0.2}}},
        )

        result = self.window(
            manager,
            since=timeutil.iso(newest - timedelta(seconds=10)),
            until=timeutil.iso(newest),
            include_samples=True,
            max_samples=5,
        )

        assert "warning" not in result
        assert result["coverage"] == 1.0
        assert result["energy_joules"] == pytest.approx(60.0, abs=0.01)
        assert result["poller"]["sampling"] == {"state": "sampling", "rate_hz": 0.2}
        assert result["outlet_shared_with"] == ["pi-b"]
        assert result["plug"] == {
            "type": "kasa",
            "address": "192.168.4.140",
            "index": 3,
        }
        assert len(result["samples"]) <= 5
        assert result["samples_bucket_seconds"] == 2.0
        assert result["server_time"] >= result["until"]

    def test_running_poller_without_readings_is_empty_not_an_error(self, manager):
        write_heartbeat(manager.db, timeutil.now(), {})

        result = self.window(manager)

        assert result["sample_count"] == 0
        assert result["coverage"] == 0.0
        assert result["energy_joules"] is None

    def test_an_outlet_the_poller_found_cannot_meter(self, manager):
        from labctl.power.base import MeteringNotSupportedError

        write_heartbeat(
            manager.db,
            timeutil.now(),
            {"boards": {"pi-a": {"state": "not_metering", "message": "no meter"}}},
        )

        with pytest.raises(MeteringNotSupportedError, match="no meter"):
            self.window(manager)

    def test_no_plug(self, manager):
        from labctl.power.metering import NoPowerPlugError

        with pytest.raises(NoPowerPlugError):
            self.window(manager, name="bare")

    def test_coverage_uses_the_pollers_own_interval(self, manager):
        """#107 review: the daemon samples every 20 s by its config; this
        process's 5 s default would call every interval a gap."""
        now = timeutil.now()
        b = sbc(manager, "pi-a")
        insert_samples(
            manager.db,
            [
                (b.id, PowerReading(5.0, 120.0, 0.04, now - timedelta(seconds=s)))
                for s in range(0, 101, 20)
            ],
        )
        write_heartbeat(manager.db, now, {"config": {"sample_interval_seconds": 20.0}})

        result = self.window(
            manager,
            since=timeutil.iso(now - timedelta(seconds=100)),
            until=timeutil.iso(now),
        )

        assert result["coverage"] == 1.0
        assert result["energy_joules"] == pytest.approx(500.0, abs=0.01)

    def test_a_window_that_just_ended_says_readings_are_pending(self, manager):
        """#107 review: asked right after until, the next reading (the one
        that covers the window's end) may not be taken yet."""
        now = timeutil.now()
        b = sbc(manager, "pi-a")
        insert_samples(
            manager.db,
            [
                (b.id, PowerReading(5.0, 120.0, 0.04, now - timedelta(seconds=s)))
                for s in (2, 7, 12)
            ],
        )
        write_heartbeat(manager.db, now, {"boards": {"pi-a": {"state": "sampling"}}})

        result = self.window(manager, since=timeutil.iso(now - timedelta(seconds=12)))

        assert result["readings_pending"] is True
        assert re.search(r"ask again in about (2\.[5-9]|3) s", result["note"])
        assert result["coverage"] < 1.0

    @pytest.mark.parametrize(
        "heartbeat",
        [None, {"boards": {"pi-a": {"state": "error", "message": "refused"}}}],
    )
    def test_nothing_pending_when_no_reading_is_coming(self, manager, heartbeat):
        """#107 review: no poller, or the outlet in error backoff: don't
        tell the agent to ask again in a second."""
        now = timeutil.now()
        b = sbc(manager, "pi-a")
        insert_samples(
            manager.db,
            [
                (b.id, PowerReading(5.0, 120.0, 0.04, now - timedelta(seconds=s)))
                for s in (2, 7, 12)
            ],
        )
        if heartbeat is not None:
            write_heartbeat(manager.db, now, heartbeat)

        result = self.window(manager, since=timeutil.iso(now - timedelta(seconds=12)))

        assert "readings_pending" not in result

    def test_readings_from_an_earlier_longer_interval_are_covered(self, manager):
        """#107 review: readings 10 s apart (an earlier config) aren't all
        gaps under today's 2 s interval."""
        now = timeutil.now()
        b = sbc(manager, "pi-a")
        insert_samples(
            manager.db,
            [
                (b.id, PowerReading(5.0, 120.0, 0.04, now - timedelta(seconds=s)))
                for s in range(0, 101, 10)
            ],
        )
        write_heartbeat(manager.db, now, {"config": {"sample_interval_seconds": 2.0}})

        result = self.window(
            manager,
            since=timeutil.iso(now - timedelta(seconds=100)),
            until=timeutil.iso(now),
        )

        assert result["coverage"] == 1.0

    def test_a_watched_board_is_pending_a_fraction_of_a_second(self, manager):
        now = timeutil.now()
        b = sbc(manager, "pi-a")
        insert_samples(
            manager.db,
            [
                (b.id, PowerReading(5.0, 120.0, 0.04, now - timedelta(seconds=s)))
                for s in (0.1, 0.4, 0.7)
            ],
        )
        write_heartbeat(
            manager.db,
            now,
            {"boards": {"pi-a": {"state": "sampling", "rate_hz": 3.0}}},
        )

        result = self.window(manager, since=timeutil.iso(now - timedelta(seconds=1)))

        assert result["readings_pending"] is True
        assert re.search(r"about 0\.[2-5] s", result["note"])

    def test_an_outage_between_the_edge_readings_is_not_covered(self, manager):
        """#107 review: with only the readings either side of an outage,
        the outage mustn't become the gap limit."""
        now = timeutil.now()
        b = sbc(manager, "pi-a")
        insert_samples(
            manager.db,
            [
                (b.id, PowerReading(5.0, 120.0, 0.04, now - timedelta(seconds=s)))
                for s in (3600, 0)
            ],
        )
        write_heartbeat(manager.db, now, {})

        result = self.window(
            manager,
            since=timeutil.iso(now - timedelta(seconds=2000)),
            until=timeutil.iso(now - timedelta(seconds=1000)),
        )

        assert result["coverage"] == 0.0
        assert result["energy_joules"] is None

    def test_an_older_window_has_nothing_pending(self, manager):
        newest = self.fill(manager)
        write_heartbeat(manager.db, timeutil.now(), {})

        result = self.window(
            manager,
            since=timeutil.iso(newest - timedelta(seconds=10)),
            until=timeutil.iso(newest - timedelta(seconds=1)),
        )

        assert "readings_pending" not in result

    def test_until_clipped(self, manager):
        self.fill(manager)
        later = timeutil.iso(timeutil.now() + timedelta(hours=1))

        assert self.window(manager, until=later)["until_clipped"] is True


class TestSbcWatch:
    def watch(self, manager, minutes, name="pi-a"):
        return sbc_watch(
            manager, sbc(manager, name), minutes, max_minutes=120, watch_hz=3.0
        )

    def activity(self, manager):
        return [
            (r["action"], r["entity_name"], json.loads(r["details"] or "{}"))
            for r in manager.db.execute(
                "SELECT action, entity_name, details FROM audit_log"
                " WHERE action LIKE 'power_%' ORDER BY id"
            )
        ]

    def test_watch_and_stop_are_recorded(self, manager):
        started = self.watch(manager, 5)
        stopped = self.watch(manager, 0)

        assert started["watching"] is True
        assert started["watch_hz"] == 3.0
        assert stopped == {
            **stopped,
            "watching": False,
            "stopped": 1,
        }
        (w_action, w_name, w_details), (u_action, _, u_details) = self.activity(manager)
        assert (w_action, w_name, w_details["minutes"]) == ("power_watch", "pi-a", 5.0)
        assert (u_action, u_details) == ("power_unwatch", {"stopped": 1})

    def test_requested_by_is_the_actor(self, manager):
        from labctl.core import audit

        with audit.activity_context("mcp-stdio:1-2", "mcp"):
            self.watch(manager, 5)

        row = manager.db.execute_one("SELECT requested_by FROM power_watches")
        assert row["requested_by"] == "mcp-stdio:1-2"

    def test_minutes_are_capped(self, manager):
        result = self.watch(manager, 500)

        assert "at most 120 minutes" in result["note"]
        ends = timeutil.from_db(result["until"])
        assert ends - timeutil.now() <= timedelta(minutes=120)

    @pytest.mark.parametrize("minutes", [-1, "ten", True, float("nan"), float("inf")])
    def test_invalid_minutes(self, manager, minutes):
        with pytest.raises(InvalidWindowError):
            self.watch(manager, minutes)

    def test_no_poller_warns(self, manager):
        assert "no power poller running" in self.watch(manager, 5)["warning"]

    def test_running_poller_no_warning(self, manager):
        write_heartbeat(manager.db, timeutil.now(), {})

        assert "warning" not in self.watch(manager, 5)

    def test_watch_hz_is_the_pollers(self, manager):
        write_heartbeat(manager.db, timeutil.now(), {"config": {"watch_hz": 2.0}})

        assert self.watch(manager, 5)["watch_hz"] == 2.0


class TestErrorCodes:
    def test_window_and_poller_codes(self):
        from labctl.power.metering import error_code

        assert error_code(InvalidWindowError("x")) == ("invalid_window", 400)
        assert error_code(NoPollerError("x")) == ("no_poller", 503)


class TestMigration:
    def test_v16_database_gains_the_power_tables(self, tmp_path):
        import sqlite3

        from labctl.core.database import SCHEMA_VERSION, get_database

        path = tmp_path / "old.db"
        db = get_database(path)
        with db.connect() as conn:
            for table in ("power_samples", "power_watches", "power_poller"):
                conn.execute(f"DROP TABLE {table}")
            conn.execute("DELETE FROM schema_version")
            conn.execute("INSERT INTO schema_version (version) VALUES (16)")

        upgraded = get_database(path)
        names = {r["name"] for r in upgraded.execute("SELECT name FROM sqlite_master")}
        assert {
            "power_samples",
            "power_watches",
            "power_poller",
            "idx_power_samples_sbc_time",
            "idx_power_samples_time",
            "idx_power_watches_expiry",
        } <= names
        assert (
            upgraded.execute_one("SELECT MAX(version) AS v FROM schema_version")["v"]
            == SCHEMA_VERSION
            == 17
        )
        with pytest.raises(sqlite3.IntegrityError):
            with upgraded.connect() as conn:
                conn.execute(
                    "INSERT INTO power_poller (id, started_at, heartbeat_at)"
                    " VALUES (2, 'x', 'x')"
                )


class TestLatestPower:
    """latest_power: the dashboard's and GET /power/latest's watts, from
    the stored readings only (#94 part 3)."""

    def latest(self, manager):
        from labctl.power.samples import latest_power

        return latest_power(manager, sample_interval_seconds=5.0)

    def store(self, manager, name, seconds_ago, watts, on=True):
        taken = timeutil.now() - timedelta(seconds=seconds_ago)
        insert_samples(
            manager.db,
            [
                (
                    sbc(manager, name).id,
                    PowerReading(watts, 120.0, 0.05, taken, outlet_on=on),
                )
            ],
        )

    def test_every_plugged_board_with_its_newest_fresh_reading(self, manager):
        self.store(manager, "pi-a", 9, 5.0)
        self.store(manager, "pi-a", 2, 6.5)
        self.store(manager, "pi-c", 1, 0.0, on=False)
        boards = {"pi-a": {"state": "sampling"}, "pi-c": {"state": "sampling"}}
        write_heartbeat(manager.db, timeutil.now(), {"boards": boards})

        result = self.latest(manager)

        assert result["poller"]["running"] is True
        assert set(result["boards"]) == {"pi-a", "pi-b", "pi-c"}  # not "bare"
        a = result["boards"]["pi-a"]
        assert a["watts"] == 6.5 and a["fresh"] is True and a["outlet_on"] is True
        assert 1.5 <= a["age_seconds"] <= 4
        assert a["state"] == "sampling" and a["watched"] is False
        c = result["boards"]["pi-c"]
        assert c["watts"] == 0.0 and c["outlet_on"] is False
        b = result["boards"]["pi-b"]
        assert b["watts"] is None and b["measured_at"] is None
        assert b["fresh"] is False and b["state"] is None

    def test_a_stale_reading_shows_its_age_but_no_watts(self, manager):
        # Past three baseline intervals (15 s): not counted as now.
        self.store(manager, "pi-a", 40, 6.0)

        a = self.latest(manager)["boards"]["pi-a"]

        assert a["watts"] is None and a["fresh"] is False
        assert a["outlet_on"] is None
        assert a["measured_at"] is not None and a["age_seconds"] >= 40

    def test_readings_older_than_the_lookback_are_not_scanned(self, manager):
        self.store(manager, "pi-a", 11 * 60, 6.0)

        a = self.latest(manager)["boards"]["pi-a"]

        assert a["measured_at"] is None and a["age_seconds"] is None

    def test_fresh_follows_the_pollers_interval(self, manager):
        # A poller sampling every 20 s: a 40 s old reading is still fresh.
        self.store(manager, "pi-a", 40, 6.0)
        config = {"config": {"sample_interval_seconds": 20}}
        write_heartbeat(manager.db, timeutil.now(), config)

        assert self.latest(manager)["boards"]["pi-a"]["watts"] == 6.0

    def test_watched_and_not_metering(self, manager):
        add_watch(manager.db, sbc(manager, "pi-a").id, 5, "test")
        boards = {"pi-c": {"state": "not_metering", "message": "no meter"}}
        write_heartbeat(manager.db, timeutil.now(), {"boards": boards})

        boards = self.latest(manager)["boards"]

        assert boards["pi-a"]["watched"] is True
        assert boards["pi-c"]["state"] == "not_metering"

    def test_one_query_for_the_boards_not_list_sbcs(self, manager, monkeypatch):
        # The dashboard asks every 5 s; list_sbcs loads every relation.
        def refuse():
            raise AssertionError("list_sbcs called")

        monkeypatch.setattr(manager, "list_sbcs", refuse)

        assert set(self.latest(manager)["boards"]) == {"pi-a", "pi-b", "pi-c"}

    def test_no_poller(self, manager):
        result = self.latest(manager)

        assert result["poller"] == {"running": False, "heartbeat_at": None}
        assert result["server_time"]
