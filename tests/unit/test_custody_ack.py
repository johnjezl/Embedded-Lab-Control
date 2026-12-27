"""Device custody, phase 2 (#86, spec #84 §7): the per-board
acknowledgement before claiming a board last released as not functional.

The core: ``SBC.custody_ack_required`` (update_sbc), the gate in
ResourceManager.claim_sbc (``acknowledge_nonfunctional``), the one
"last release statement" helper the gate and the web page share, and the
records (the acknowledged claim's activity row, the refusal's audit)."""

import json
import sqlite3
import threading
from contextlib import closing
from unittest.mock import patch

import pytest

from labctl.core import audit, timeutil
from labctl.core.database import get_database
from labctl.core.manager import ResourceManager
from labctl.core.models import (
    SBC,
    ClaimConflict,
    NonfunctionalRelease,
    NonfunctionalUnacknowledgedError,
    ReleaseReason,
    ReleaseStatement,
    UnknownSBCError,
)

A = "mcp-stdio:100-1"
B = "mcp-stdio:200-2"
C = "mcp-stdio:300-3"


@pytest.fixture(autouse=True)
def reset_audit_context():
    audit.set_context("internal", "internal")
    yield
    audit.set_context("internal", "internal")


def _new_manager(path):
    m = ResourceManager(get_database(path))
    m.create_sbc(name="pi-1")
    m.create_sbc(name="pi-2")
    return m


@pytest.fixture
def manager(tmp_path, clock):
    return _new_manager(tmp_path / "lab.db")


def _on(m, sbc="pi-1", value=True):
    m.update_sbc(m.get_sbc_by_name(sbc).id, custody_ack_required=value)


def _claim(m, session=A, sbc="pi-1", seconds=3600, **kw):
    return m.claim_sbc(
        sbc_name=sbc,
        agent_name=session,
        session_id=session,
        session_kind="mcp-stdio",
        duration_seconds=seconds,
        reason="testing",
        grace_seconds=0,
        **kw,
    )


def _release(m, session=A, sbc="pi-1", **statement):
    return m.release_claim(
        sbc,
        session,
        statement=ReleaseStatement(**statement) if statement else None,
    )


def _broken_by(m, session=A, sbc="pi-1", state="kernel panics at boot"):
    """``session`` claims ``sbc`` and releases it as not functional."""
    claim = _claim(m, session, sbc, acknowledge_nonfunctional=True)
    _release(m, session, sbc, functional="no", functional_state=state)
    return claim


def _expire_open(m, clock):
    """Let every open claim run out (not swept yet)."""
    clock.advance(3601)


def _activity(m):
    """Every activity row, without its id and time: what callers see."""
    rows = m.db.execute(
        "SELECT action, entity_type, entity_id, entity_name, result, actor,"
        " source, agent, details FROM audit_log ORDER BY id"
    )
    return [tuple(r) for r in rows]


def _claims(m):
    rows = m.db.execute("SELECT * FROM claims ORDER BY id")
    return [dict(r) for r in rows]


def _events(m, order_desc=True):
    """Activity events, newest first, with their details parsed."""
    events = audit.query_events(m.db, limit=500, order_desc=order_desc)
    for event in events:
        event["details"] = json.loads(event["details"]) if event["details"] else None
    return events


def _refusals(m):
    return [r for r in _events(m) if r["action"] == "claim_refused"]


# ---------------------------------------------------------------- the setting


class TestSetting:
    def test_off_by_default_everywhere(self, manager):
        sbc = manager.get_sbc_by_name("pi-1")
        assert sbc.custody_ack_required is False
        assert sbc.to_dict()["custody_ack_required"] is False
        assert sbc.to_dict(include_ids=True)["custody_ack_required"] is False
        assert manager.list_sbcs()[0].custody_ack_required is False

    def test_set_and_clear_are_audited(self, manager):
        sbc = manager.get_sbc_by_name("pi-1")
        updated = manager.update_sbc(sbc.id, custody_ack_required=True)
        assert updated.custody_ack_required is True
        assert manager.get_sbc_by_name("pi-1").to_dict()["custody_ack_required"]
        manager.update_sbc(sbc.id, custody_ack_required=False)
        assert manager.get_sbc_by_name("pi-1").custody_ack_required is False
        messages = [
            r["details"]["message"]
            for r in _events(manager, order_desc=False)
            if r["action"] == "update"
        ]
        assert messages == [
            "Updated SBC pi-1: custody_ack_required=true",
            "Updated SBC pi-1: custody_ack_required=false",
        ]

    def test_none_leaves_it(self, manager):
        _on(manager)
        sbc = manager.get_sbc_by_name("pi-1")
        manager.update_sbc(sbc.id, description="d")
        assert manager.get_sbc_by_name("pi-1").custody_ack_required is True

    @pytest.mark.parametrize("bad", [1, 0, "true", "false", "", [], 1.0])
    def test_non_bool_refused_before_anything_is_written(self, manager, bad):
        sbc = manager.get_sbc_by_name("pi-1")
        before = _activity(manager)
        with pytest.raises(ValueError, match="custody_ack_required"):
            manager.update_sbc(sbc.id, description="changed", custody_ack_required=bad)
        after = manager.get_sbc_by_name("pi-1")
        assert after.custody_ack_required is False
        assert after.description is None
        assert _activity(manager) == before

    def test_from_row_without_the_column(self):
        """A pre-v18 row (no column) reads as off."""
        with closing(sqlite3.connect(":memory:")) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT 1 AS id, 'x' AS name, NULL AS project, NULL AS description,"
                " 'root' AS ssh_user, 'unknown' AS status, NULL AS created_at,"
                " NULL AS updated_at"
            ).fetchone()
        assert SBC.from_row(row).custody_ack_required is False

    def test_check_constraint_holds(self, manager):
        with pytest.raises(sqlite3.IntegrityError):
            with manager.db.connect() as conn:
                conn.execute("UPDATE sbcs SET custody_ack_required = 2")


# ------------------------------------------------- setting off: Phase 1 exactly


def _scenario(m, clock, ack, last):
    """A claim on pi-1 after ``last`` (a release statement, or "expired"),
    with the setting off; returns what the claim returned."""
    _claim(m, B)
    if last == "expired":
        _expire_open(m, clock)
    else:
        _release(m, B, **last)
    clock.advance(5)
    extra = {"acknowledge_nonfunctional": True} if ack else {}
    claim = _claim(m, C, **extra)
    return claim


class TestSettingOffIsPhaseOne:
    @pytest.mark.parametrize(
        "last",
        [
            {"functional": "no", "functional_state": "dead"},
            {"functional": "yes"},
            {},
            "expired",
        ],
    )
    def test_results_and_records_identical(self, tmp_path, clock, last):
        """The same history, claimed with and without the flag (and by an
        old caller that doesn't know it), gives the same claim, rows and
        activity: the flag is accepted and ignored."""
        start = clock.now
        out = {}
        for variant in ("old", "false", "true"):
            clock.now = start
            m = _new_manager(tmp_path / f"{variant}.db")
            if variant == "old":
                _claim(m, B)
                if last == "expired":
                    _expire_open(m, clock)
                else:
                    _release(m, B, **last)
                clock.advance(5)
                claim = m.claim_sbc(
                    "pi-1", C, C, "mcp-stdio", 3600, "testing", grace_seconds=0
                )
            else:
                claim = _scenario(m, clock, variant == "true", last)
            custody = m.get_custody("pi-1", C)
            out[variant] = (
                claim.to_dict(),
                claim.acknowledged_release,
                _claims(m),
                _activity(m),
                custody,
            )
        assert out["old"] == out["false"] == out["true"]
        assert out["true"][1] is None

    def test_conflict_identical(self, tmp_path, clock):
        start = clock.now
        out = []
        for ack in (False, True):
            clock.now = start
            m = _new_manager(tmp_path / f"{ack}.db")
            _broken_by(m, B)
            _claim(m, A)
            with pytest.raises(ClaimConflict) as exc:
                _claim(m, C, acknowledge_nonfunctional=ack)
            out.append((str(exc.value), exc.value.claim.to_dict(), _activity(m)))
        assert out[0] == out[1]

    def test_never_refused_after_no(self, manager):
        _broken_by(manager, B)
        claim = _claim(manager, C)
        assert claim.acknowledged_release is None
        assert _refusals(manager) == []

    def test_statement_not_read_when_off(self, manager):
        """With the setting off the gate reads nothing more: even a broken
        statement lookup doesn't matter."""
        _broken_by(manager, B)
        with patch.object(
            ResourceManager, "_last_statement", side_effect=sqlite3.OperationalError
        ):
            assert _claim(manager, C).id is not None


# ------------------------------------------------------- the gate, setting on


class TestGate:
    def test_no_refuses_without(self, manager):
        broken = _broken_by(manager, B)
        _on(manager)
        before_claims, before_activity = _claims(manager), _activity(manager)
        with pytest.raises(NonfunctionalUnacknowledgedError) as exc:
            _claim(manager, C)
        release = exc.value.release
        assert release.claim_id == broken.id
        assert release.agent_name == B
        assert release.custody_id == broken.custody_id
        assert release.functional_state == "kernel panics at boot"
        assert release.released_at == manager._get_claim_by_id(broken.id).released_at
        assert exc.value.sbc_name == "pi-1"
        assert "acknowledge_nonfunctional=true" in str(exc.value)
        assert f"by '{B}'" in str(exc.value)
        assert "kernel panics at boot" in str(exc.value)
        # Nothing claimed, nothing recorded by the core (the surface audits).
        assert _claims(manager) == before_claims
        assert _activity(manager) == before_activity
        assert manager.get_open_claim("pi-1") is None

    def test_no_succeeds_with_and_records_it(self, manager):
        broken = _broken_by(manager, B)
        _on(manager)
        claim = _claim(manager, C, acknowledge_nonfunctional=True)
        assert claim.acknowledged_release == broken.id
        assert "acknowledged" not in str(claim.to_dict())
        row = _events(manager)[0]
        assert row["action"] == "claim"
        assert row["details"]["acknowledged_nonfunctional"] is True
        assert row["details"]["released_claim"] == broken.id
        assert "acknowledged the last release as not functional" in (
            row["details"]["message"]
        )
        assert row["details"]["message"].startswith(
            f"Claimed by {C} (mcp-stdio) for 3600s: testing; "
        )
        # Not stored on the claim row.
        cols = set(_claims(manager)[-1])
        assert not {c for c in cols if "ack" in c}

    @pytest.mark.parametrize(
        "statement", [{"functional": "yes"}, {"functional": "unknown"}, {}]
    )
    def test_yes_unknown_plain_never_trigger(self, manager, statement):
        _claim(manager, B)
        _release(manager, B, **statement)
        _on(manager)
        claim = _claim(manager, C)
        assert claim.acknowledged_release is None

    def test_no_history_never_triggers(self, manager):
        _on(manager)
        assert _claim(manager, C).acknowledged_release is None

    def test_flag_when_not_needed_records_nothing(self, manager):
        _claim(manager, B)
        _release(manager, B, functional="yes")
        _on(manager)
        claim = _claim(manager, C, acknowledge_nonfunctional=True)
        assert claim.acknowledged_release is None
        row = _events(manager)[0]
        assert row["details"] == {
            "message": f"Claimed by {C} (mcp-stdio) for 3600s: testing"
        }

    @pytest.mark.parametrize("bad", ["true", 1, None, "yes"])
    def test_non_bool_flag_refused_first(self, manager, bad):
        before = _claims(manager)
        with pytest.raises(TypeError, match="acknowledge_nonfunctional"):
            _claim(manager, C, acknowledge_nonfunctional=bad)
        assert _claims(manager) == before

    def test_the_holder_that_released_no_must_acknowledge(self, manager):
        _broken_by(manager, A)
        _on(manager)
        with pytest.raises(NonfunctionalUnacknowledgedError):
            _claim(manager, A)
        assert _claim(manager, A, acknowledge_nonfunctional=True).id

    def test_own_active_claim_is_a_conflict_not_a_refusal(self, manager):
        _broken_by(manager, B)
        _on(manager)
        _claim(manager, A, acknowledge_nonfunctional=True)
        with pytest.raises(ClaimConflict):
            _claim(manager, A)

    def test_someone_elses_claim_is_a_conflict(self, manager):
        _broken_by(manager, B)
        _on(manager)
        _claim(manager, A, acknowledge_nonfunctional=True)
        with pytest.raises(ClaimConflict):
            _claim(manager, C)

    def test_own_expired_claim_re_claim_needs_it(self, manager, clock):
        broken = _broken_by(manager, B)
        _on(manager)
        old = _claim(manager, A, acknowledge_nonfunctional=True)
        _expire_open(manager, clock)
        with pytest.raises(NonfunctionalUnacknowledgedError) as exc:
            _claim(manager, A)
        assert exc.value.release.claim_id == broken.id
        # The replacement was rolled back: the old claim is still open.
        assert manager.get_open_claim("pi-1").id == old.id
        new = _claim(manager, A, acknowledge_nonfunctional=True)
        assert new.acknowledged_release == broken.id
        assert manager._get_claim_by_id(old.id).release_reason == (
            ReleaseReason.EXPIRED
        )

    def test_other_board_unaffected(self, manager):
        _broken_by(manager, B)
        _on(manager)
        _on(manager, "pi-2")
        assert _claim(manager, C, "pi-2").acknowledged_release is None

    def test_pre_v16_statement_without_functional_is_unknown(self, manager):
        claim = _claim(manager, B)
        _release(manager, B)
        with manager.db.connect() as conn:
            conn.execute(
                "UPDATE claims SET release_functional = NULL WHERE id = ?",
                (claim.id,),
            )
        _on(manager)
        assert _claim(manager, C).acknowledged_release is None


# ----------------------------------------- which statement: S3's sequences


class TestWhichStatement:
    def test_expired_neither_triggers_nor_clears(self, manager, clock):
        """A releases no -> B (acknowledged) expires -> C must still
        acknowledge, and the refusal names A's release."""
        broken = _broken_by(manager, A)
        _on(manager)
        _claim(manager, B, acknowledge_nonfunctional=True)
        _expire_open(manager, clock)
        with pytest.raises(NonfunctionalUnacknowledgedError) as exc:
            _claim(manager, C)
        assert exc.value.release.claim_id == broken.id
        assert exc.value.release.agent_name == A

    def test_session_lost_neither_triggers_nor_clears(self, manager):
        broken = _broken_by(manager, A)
        _on(manager)
        _claim(manager, B, acknowledge_nonfunctional=True)
        manager.end_session_claims(B)
        with pytest.raises(NonfunctionalUnacknowledgedError) as exc:
            _claim(manager, C)
        assert exc.value.release.claim_id == broken.id

    def test_force_released_neither_triggers_nor_clears(self, manager):
        broken = _broken_by(manager, A)
        _on(manager)
        _claim(manager, B, acknowledge_nonfunctional=True)
        manager.force_release_claim("pi-1", "operator took it")
        with pytest.raises(NonfunctionalUnacknowledgedError) as exc:
            _claim(manager, C)
        assert exc.value.release.claim_id == broken.id

    @pytest.mark.parametrize("end", ["expired", "session", "force"])
    def test_ending_without_statement_alone_never_triggers(self, manager, clock, end):
        _claim(manager, B)
        _release(manager, B, functional="yes")
        _on(manager)
        _claim(manager, A)
        if end == "expired":
            _expire_open(manager, clock)
        elif end == "session":
            manager.end_session_claims(A)
        else:
            manager.force_release_claim("pi-1", "x")
        assert _claim(manager, C).acknowledged_release is None

    @pytest.mark.parametrize(
        "statement", [{"functional": "yes"}, {"functional": "unknown"}, {}]
    )
    def test_later_statement_other_than_no_clears(self, manager, statement):
        _broken_by(manager, A)
        _on(manager)
        _claim(manager, B, acknowledge_nonfunctional=True)
        _release(manager, B, **statement)
        assert _claim(manager, C).acknowledged_release is None

    def test_later_no_is_the_one_named(self, manager):
        _broken_by(manager, A)
        _on(manager)
        _claim(manager, B, acknowledge_nonfunctional=True)
        _release(manager, B, functional="no", functional_state="worse")
        with pytest.raises(NonfunctionalUnacknowledgedError) as exc:
            _claim(manager, C)
        assert exc.value.release.agent_name == B
        assert exc.value.release.functional_state == "worse"

    def test_turning_the_setting_on_applies_to_an_earlier_no(self, manager):
        _broken_by(manager, A)
        assert _claim(manager, B).acknowledged_release is None
        _release(manager, B, functional="no")
        _on(manager)
        with pytest.raises(NonfunctionalUnacknowledgedError):
            _claim(manager, C)
        _on(manager, value=False)
        assert _claim(manager, C).acknowledged_release is None

    def test_same_statement_as_last_fingerprint(self, manager, clock):
        """The gate's statement is the claim Phase 1's last_fingerprint
        comes from."""
        _claim(manager, A)
        _release(manager, A, functional="yes", fingerprint={"k": "old"})
        _claim(manager, B, acknowledge_nonfunctional=True)
        _release(manager, B, functional="no", fingerprint={"k": "broken"})
        _claim(manager, A)
        _expire_open(manager, clock)  # ends without a statement
        _on(manager)
        with pytest.raises(NonfunctionalUnacknowledgedError) as exc:
            _claim(manager, C)
        block = manager.get_custody("pi-1", C, full=True)
        assert block["last_fingerprint"] == {"k": "broken"}
        assert exc.value.release.agent_name == B

    def test_last_nonfunctional_release(self, manager):
        assert manager.last_nonfunctional_release("pi-1") is None
        broken = _broken_by(manager, A)
        found = manager.last_nonfunctional_release("pi-1")
        assert isinstance(found, NonfunctionalRelease)
        assert found.claim_id == broken.id
        # Whatever the setting says.
        _on(manager)
        assert manager.last_nonfunctional_release("pi-1") == found
        _claim(manager, B, acknowledge_nonfunctional=True)
        _release(manager, B, functional="yes")
        assert manager.last_nonfunctional_release("pi-1") is None
        with pytest.raises(UnknownSBCError):
            manager.last_nonfunctional_release("nope")

    def test_release_to_dict(self, manager):
        broken = _broken_by(manager, A)
        found = manager.last_nonfunctional_release("pi-1")
        assert found.to_dict() == {
            "claim_id": broken.id,
            "agent_name": A,
            "custody_id": broken.custody_id,
            "released_at": timeutil.iso(found.released_at),
            "functional_state": "kernel panics at boot",
        }


# ------------------------------------------------- atomicity and failure


class TestAtomicity:
    def test_refusal_rolls_back_the_sweep(self, manager, clock):
        """The refused call's sweep of another board's expired claim is
        rolled back, so nothing it swept is recorded; the next sweep
        records it once."""
        _broken_by(manager, A)
        _on(manager)
        other = _claim(manager, B, "pi-2", seconds=60)
        clock.advance(120)
        before = _activity(manager)
        with pytest.raises(NonfunctionalUnacknowledgedError):
            _claim(manager, C)
        assert manager._get_claim_by_id(other.id).released_at is None
        assert _activity(manager) == before
        assert manager.expire_stale_claims(grace_seconds=0) == 1
        expired = [r for r in _events(manager) if r["action"] == "claim_expired"]
        assert len(expired) == 1

    def test_failed_lookup_fails_closed(self, manager, clock):
        _broken_by(manager, A)
        _on(manager)
        other = _claim(manager, B, "pi-2", seconds=60)
        clock.advance(120)
        before_claims, before_activity = _claims(manager), _activity(manager)
        with patch.object(
            ResourceManager,
            "_last_statement",
            side_effect=sqlite3.OperationalError("disk I/O error"),
        ):
            with pytest.raises(sqlite3.OperationalError):
                _claim(manager, C, acknowledge_nonfunctional=True)
            with pytest.raises(sqlite3.OperationalError):
                _claim(manager, C)
        assert _claims(manager) == before_claims
        assert _activity(manager) == before_activity
        assert _refusals(manager) == []
        assert manager._get_claim_by_id(other.id).released_at is None

    def test_failed_setting_read_fails_closed(self, manager):
        _on(manager)
        before = _claims(manager)
        with patch.object(
            ResourceManager,
            "_release_to_acknowledge",
            side_effect=sqlite3.OperationalError("locked"),
        ):
            with pytest.raises(sqlite3.OperationalError):
                _claim(manager, C)
        assert _claims(manager) == before

    def _interleave(self, manager, other):
        """Run ``other`` in a thread while claim_sbc is inside its write
        transaction at the gate (after the sweep and the conflict check);
        return (whether it was still blocked when the gate ran, the
        thread, its outcome list)."""
        original = ResourceManager._release_to_acknowledge
        outcome: list = []
        blocked: list = []

        def run():
            try:
                outcome.append(other())
            except Exception as exc:  # noqa: BLE001
                outcome.append(exc)

        thread = threading.Thread(target=run)

        def gate(self, conn, sbc_id):
            thread.start()
            thread.join(timeout=0.5)
            blocked.append(thread.is_alive())
            return original(self, conn, sbc_id)

        return gate, thread, outcome, blocked

    def test_settings_edit_racing_the_gate_waits(self, manager):
        """Turning the setting off while a claim is at its gate: the edit
        waits for the claim's transaction, so the claim is refused as the
        setting was (claim, then edit), never half of each."""
        _broken_by(manager, A)
        _on(manager)
        sbc_id = manager.get_sbc_by_name("pi-1").id
        gate, thread, outcome, blocked = self._interleave(
            manager, lambda: manager.update_sbc(sbc_id, custody_ack_required=False)
        )
        with patch.object(ResourceManager, "_release_to_acknowledge", gate):
            with pytest.raises(NonfunctionalUnacknowledgedError):
                _claim(manager, C)
        thread.join(timeout=10)
        assert blocked == [True]
        assert outcome and not isinstance(outcome[0], Exception)
        assert manager.get_sbc_by_name("pi-1").custody_ack_required is False
        assert _claim(manager, C).acknowledged_release is None

    def test_release_racing_the_claim_is_one_serial_order(self, manager, clock):
        """B holds a claim that ran out (grace 0) after A released no. C's
        claim sweeps it and reaches the gate; B's release with "yes"
        meanwhile waits for C's transaction. One serial order: C (refused,
        its sweep rolled back), then B's release (which finds its claim
        still open but expired: no active claim). Never "C passed because
        of a yes that wasn't committed"."""
        broken = _broken_by(manager, A)
        _on(manager)
        _claim(manager, B, acknowledge_nonfunctional=True, seconds=60)
        clock.advance(120)
        gate, thread, outcome, blocked = self._interleave(
            manager, lambda: _release(manager, B, functional="yes")
        )
        with patch.object(ResourceManager, "_release_to_acknowledge", gate):
            with pytest.raises(NonfunctionalUnacknowledgedError) as exc:
                _claim(manager, C)
        thread.join(timeout=10)
        assert blocked == [True]
        assert exc.value.release.claim_id == broken.id
        from labctl.core.models import ClaimNotFoundError

        assert isinstance(outcome[0], ClaimNotFoundError)
        assert manager.last_nonfunctional_release("pi-1").claim_id == broken.id

    def test_release_committed_before_the_claim_clears(self, manager):
        """The other serial order: B's yes commits first; C needs nothing."""
        _broken_by(manager, A)
        _on(manager)
        _claim(manager, B, acknowledge_nonfunctional=True)
        thread = threading.Thread(target=lambda: _release(manager, B, functional="yes"))
        thread.start()
        thread.join(timeout=10)
        assert _claim(manager, C).acknowledged_release is None


# ---------------------------------------------------------------- refusal audit


class TestRefusalRecord:
    def test_record_claim_refusal_reason(self, manager):
        broken = _broken_by(manager, A)
        manager.record_claim_refusal(
            "pi-1",
            "nonfunctional_unacknowledged",
            attempted="claim_sbc",
            released_claim=broken.id,
        )
        row = _refusals(manager)[0]
        assert row["result"] == "forbidden"
        assert row["details"] == {
            "reason": "nonfunctional_unacknowledged",
            "attempted": "claim_sbc",
            "released_claim": broken.id,
        }

    def test_other_reasons_unchanged(self, manager):
        manager.record_claim_refusal("pi-1", "claimed", attempted="power_on")
        assert _refusals(manager)[0]["details"] == {
            "reason": "claimed",
            "attempted": "power_on",
        }

    def test_refusal_is_custody_ignored(self):
        from labctl.core.custody import CUSTODY_IGNORED_ACTIONS

        assert ("claim_refused", "sbc") in CUSTODY_IGNORED_ACTIONS


def test_message_names_each_surfaces_flag():
    release = NonfunctionalRelease(
        claim_id=7,
        agent_name="bot",
        custody_id="cli:bob",
        released_at=timeutil.from_db("2026-12-01 10:00:00.000000"),
        functional_state=None,
    )
    exc = NonfunctionalUnacknowledgedError("pi-1", release)
    assert str(exc) == (
        "SBC 'pi-1' was last released as not functional by 'bot' at "
        "2026-12-01T10:00:00.000000Z: no functional_state given. This board "
        "requires an acknowledgement to claim it after that: claim again "
        "with acknowledge_nonfunctional=true"
    )
    assert exc.message_for("--acknowledge-nonfunctional").endswith(
        "claim again with --acknowledge-nonfunctional"
    )


def test_released_at_unknown_text():
    release = NonfunctionalRelease(1, "bot", None, None, "x")
    assert "at an unknown time: x" in release.text()
