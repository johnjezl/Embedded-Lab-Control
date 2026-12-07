"""Device custody, phase 1 (#85, spec #84): custody identity, release
statements, the observed state at release, and the custody block that
ResourceManager.get_custody builds from claims and the activity log."""

import ast
import json
import sqlite3
from datetime import timedelta
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from labctl.core import audit, timeutil
from labctl.core.custody import (
    CUSTODY_ACTIONS,
    CUSTODY_COMPACT_MAX_BYTES,
    CUSTODY_CONFIG_ACTIONS,
    CUSTODY_IGNORED_ACTIONS,
    CUSTODY_UNCHANGED_MAX_CHARS,
    actor_holds_claim,
    compact_block,
    truncate,
    unchanged_block,
)
from labctl.core.database import get_database
from labctl.core.manager import ResourceManager
from labctl.core.models import (
    ChannelState,
    Claim,
    ClaimActor,
    ClaimConflict,
    ClaimNotFoundError,
    DriverName,
    InvalidCustodyIdError,
    InvalidReleaseStatementError,
    PlugType,
    PortType,
    ReleaseReason,
    ReleaseStatement,
    ShapeMode,
    UnknownSBCError,
    cli_session_id,
    validate_custody_id,
)

SRC = Path(__file__).resolve().parents[2] / "src" / "labctl"
SCHEMA_V15 = Path(__file__).resolve().parents[1] / "fixtures" / "schema_v15.sql"

MCP_A = "mcp-stdio:100-1"
MCP_B = "mcp-stdio:200-2"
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


def _v15_database(tmp_path) -> Path:
    """A database as the v15 code created it (tests/fixtures/schema_v15.sql,
    dumped from commit 033ecfc), not yet upgraded."""
    path = tmp_path / "v15.db"
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA_V15.read_text())
    conn.close()
    return path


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
):
    return m.claim_sbc(
        sbc_name=sbc,
        agent_name=agent or session,
        session_id=session,
        session_kind=kind,
        duration_seconds=seconds,
        reason=reason,
        owner=owner,
        custody_id=custody,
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


class TestValidateCustodyId:
    @pytest.mark.parametrize("value", [None, "", "   ", "\t\n"])
    def test_none_or_blank_means_default(self, value):
        assert validate_custody_id(value) is None

    def test_stripped(self):
        assert validate_custody_id("  task-42 ") == "task-42"

    def test_128_characters_boundary(self):
        assert validate_custody_id("x" * 128) == "x" * 128
        assert validate_custody_id("é" * 128) == "é" * 128  # characters, not bytes
        with pytest.raises(InvalidCustodyIdError, match="129 characters"):
            validate_custody_id("x" * 129)

    @pytest.mark.parametrize("value", [42, 1.5, True, ["a"], {"a": 1}, b"abc"])
    def test_not_a_string(self, value):
        with pytest.raises(InvalidCustodyIdError, match="must be a string"):
            validate_custody_id(value)

    @pytest.mark.parametrize("ch", ["\x07", "\x1b", "​", "‮", "\x7f"])
    def test_control_and_invisible_characters(self, ch):
        with pytest.raises(InvalidCustodyIdError, match="U\\+"):
            validate_custody_id(f"task{ch}42")

    def test_is_a_value_error(self):
        assert issubclass(InvalidCustodyIdError, ValueError)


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


# ---------------------------------------------------------------------------
# Release statement
# ---------------------------------------------------------------------------


class TestReleaseStatementValidation:
    def test_defaults(self):
        s = ReleaseStatement()
        assert (s.summary, s.functional_state, s.functional, s.fingerprint) == (
            None,
            None,
            "unknown",
            None,
        )

    @pytest.mark.parametrize(
        "field, limit", [("summary", 2048), ("functional_state", 1024)]
    )
    def test_text_limits_in_bytes(self, field, limit):
        assert getattr(ReleaseStatement(**{field: "a" * limit}), field) == "a" * limit
        with pytest.raises(InvalidReleaseStatementError) as exc:
            ReleaseStatement(**{field: "a" * (limit + 1)})
        assert exc.value.field == field
        assert f"{limit + 1} bytes" in str(exc.value)
        assert f"limit is {limit} bytes" in str(exc.value)
        # Multibyte: é is two bytes, so limit/2 of them is exactly the limit.
        ReleaseStatement(**{field: "é" * (limit // 2)})
        with pytest.raises(InvalidReleaseStatementError):
            ReleaseStatement(**{field: "é" * (limit // 2) + "a"})
        # A four-byte character one past the limit.
        with pytest.raises(InvalidReleaseStatementError):
            ReleaseStatement(**{field: "a" * (limit - 3) + "😀"})
        ReleaseStatement(**{field: "a" * (limit - 4) + "😀"})

    @pytest.mark.parametrize("field", ["summary", "functional_state"])
    def test_text_blank_is_none_and_type_checked(self, field):
        assert getattr(ReleaseStatement(**{field: "  \n "}), field) is None
        assert getattr(ReleaseStatement(**{field: "  x "}), field) == "x"
        with pytest.raises(InvalidReleaseStatementError) as exc:
            ReleaseStatement(**{field: 5})
        assert exc.value.field == field

    @pytest.mark.parametrize(
        "value, expected",
        [
            (None, "unknown"),
            ("yes", "yes"),
            ("NO", "no"),
            ("  Unknown \n", "unknown"),
            ("Yes", "yes"),
        ],
    )
    def test_functional_accepted(self, value, expected):
        assert ReleaseStatement(functional=value).functional == expected

    @pytest.mark.parametrize("value", ["maybe", "", "y", "true", True, 1, ["yes"]])
    def test_functional_refused(self, value):
        with pytest.raises(InvalidReleaseStatementError) as exc:
            ReleaseStatement(functional=value)
        assert exc.value.field == "functional"

    def test_fingerprint_key_count(self):
        ok = {f"k{i}": "v" for i in range(32)}
        assert ReleaseStatement(fingerprint=ok).fingerprint == ok
        with pytest.raises(InvalidReleaseStatementError, match="33 keys"):
            ReleaseStatement(fingerprint={f"k{i}": "v" for i in range(33)})

    def test_fingerprint_size_in_bytes(self):
        # {"k":"<v>"} is 8 bytes of JSON around the value.
        ReleaseStatement(fingerprint={"k": "a" * 2040})
        with pytest.raises(InvalidReleaseStatementError, match="2049 bytes"):
            ReleaseStatement(fingerprint={"k": "a" * 2041})
        # Non-ASCII counts as UTF-8, not as \\u escapes.
        ReleaseStatement(fingerprint={"k": "é" * 1020})
        with pytest.raises(InvalidReleaseStatementError):
            ReleaseStatement(fingerprint={"k": "é" * 1020 + "a"})

    @pytest.mark.parametrize("value", [1, 1.5, True, None, ["a"], {"a": "b"}])
    def test_fingerprint_values_must_be_strings(self, value):
        with pytest.raises(InvalidReleaseStatementError) as exc:
            ReleaseStatement(fingerprint={"k": value})
        assert exc.value.field == "fingerprint"

    @pytest.mark.parametrize("key", ["", "  ", 1, None])
    def test_fingerprint_keys_must_be_non_empty_strings(self, key):
        with pytest.raises(InvalidReleaseStatementError):
            ReleaseStatement(fingerprint={key: "v"})

    @pytest.mark.parametrize("value", ["k=v", ["k", "v"], 5])
    def test_fingerprint_must_be_an_object(self, value):
        with pytest.raises(InvalidReleaseStatementError):
            ReleaseStatement(fingerprint=value)

    def test_empty_fingerprint_is_none(self):
        assert ReleaseStatement(fingerprint={}).fingerprint is None

    def test_is_a_value_error(self):
        assert issubclass(InvalidReleaseStatementError, ValueError)


class TestReleaseWithStatement:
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

    def test_released_meanwhile_is_not_overwritten(self, manager, monkeypatch):
        claim = _claim(manager)
        real = manager.observed_state

        def expire_first(sbc, since=None):
            # A sweep ends the claim between the check and the UPDATE.
            manager.db.execute_modify(
                "UPDATE claims SET released_at = '2000-01-01 00:00:00',"
                " release_reason = 'expired' WHERE id = ?",
                (claim.id,),
            )
            return real(sbc, since)

        monkeypatch.setattr(manager, "observed_state", expire_first)
        with pytest.raises(ClaimNotFoundError):
            _release(manager, summary="done")
        stored = manager._get_claim_by_id(claim.id)
        assert stored.release_reason.value == "expired"
        assert stored.release_summary is None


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
            ctrl._run("sdwire_to_host", lambda: None)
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


class TestActorHoldsClaim:
    def _c(self, session, kind, owner=None):
        return Claim(session_id=session, session_kind=kind, owner=owner)

    def test_mcp_stdio(self):
        claim = self._c("mcp-stdio:1-1", "mcp-stdio")
        assert actor_holds_claim("mcp-stdio:1-1", claim)
        assert not actor_holds_claim("mcp-stdio:1-2", claim)

    def test_mcp_http_session_and_owner(self):
        claim = self._c("mcp-http:1-1:alice", "mcp-http", owner="alice")
        assert actor_holds_claim("mcp-http:1-1:alice", claim)
        assert actor_holds_claim("mcp-http:2-2:alice", claim)
        assert actor_holds_claim("api:alice", claim)
        assert actor_holds_claim("web:alice", claim)
        assert not actor_holds_claim("mcp-http:2-2:bob", claim)
        assert not actor_holds_claim("cli:alice", claim)  # CLI has no owner

    def test_mcp_http_unauthenticated(self):
        claim = self._c("mcp-http:1-1", "mcp-http")
        assert actor_holds_claim("mcp-http:1-1", claim)
        assert not actor_holds_claim("mcp-http:2-2", claim)
        assert not actor_holds_claim("api:anonymous", claim)

    def test_rest_owned(self):
        claim = self._c("web:alice", "web", owner="alice")
        assert actor_holds_claim("api:alice", claim)
        assert actor_holds_claim("web:alice", claim)
        assert actor_holds_claim("mcp-http:3-3:alice", claim)
        assert not actor_holds_claim("api:bob", claim)

    def test_rest_unauthenticated(self):
        claim = self._c("web:anonymous", "web")
        assert actor_holds_claim("api:anonymous", claim)
        assert not actor_holds_claim("mcp-http:1-1:anonymous", claim)

    def test_cli(self):
        claim = self._c(cli_session_id("john"), "cli")
        assert actor_holds_claim("cli:john", claim)
        assert not actor_holds_claim("cli:jo", claim)
        assert not actor_holds_claim("cli:john@lab", claim)
        assert not actor_holds_claim("api:john", claim)

    @pytest.mark.parametrize("actor", ["", None, "internal", "system", "daemon:x"])
    def test_others(self, actor):
        assert not actor_holds_claim(actor, self._c(cli_session_id("john"), "cli"))


# ---------------------------------------------------------------------------
# get_custody arguments, since, the caller's current claim
# ---------------------------------------------------------------------------


class TestGetCustodyArguments:
    def test_unknown_board(self, manager):
        with pytest.raises(UnknownSBCError):
            manager.get_custody("nope", "me")

    @pytest.mark.parametrize("value", ["", "  ", None, 5, "a\x00b", "a\u200bb"])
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
            "last_fingerprint",
        ]


# ---------------------------------------------------------------------------
# Size: compact under ~1.5 KB, full untruncated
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
        # audit.Target.record / .run and sdwire's _run record on a board
        # (entity "sbc", or the Target's literal entity type, below).
        "record": (0, "target"),
        "run": (0, "target"),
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
        if name in ("record", "run") and not (
            isinstance(func, ast.Attribute) and self._is_target(func)
        ):
            return
        if name == "_run" and rel not in self.RUN_FILES:
            return
        action_spec, entity_spec = self.RECORDERS[name]
        actions = [self._arg(call, action_spec)]
        if name == "_run_on_outlet":
            actions.append(self._arg(call, "sharer_action"))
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


def test_schema_has_the_custody_index(manager):
    plan = " ".join(
        str(r[-1])
        for r in manager.db.execute(
            "EXPLAIN QUERY PLAN SELECT * FROM claims WHERE sbc_id = 1"
            " AND custody_id = 'x'"
        )
    )
    assert "idx_claims_custody" in plan


def test_check_constraint_on_release_functional(manager):
    claim = _claim(manager)
    with pytest.raises(sqlite3.IntegrityError):
        manager.db.execute_modify(
            "UPDATE claims SET release_functional = 'maybe' WHERE id = ?",
            (claim.id,),
        )


# ---------------------------------------------------------------------------
# Review round 1 (#85): fixes and the reviewer's cases
# ---------------------------------------------------------------------------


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


class TestReviewerCases:
    """Cases from the round 1 review, adapted."""

    HTTP_ALICE = "mcp-http:1-1:alice"

    def test_explicit_custody_ids_are_different_holders_same_owner(
        self, manager, clock
    ):
        """Two MCP HTTP connections of one user share a claim session; with
        the per-connection custody_id the MCP surface passes, they are two
        holders while claim enforcement sees one owner."""
        http = dict(session=self.HTTP_ALICE, kind="mcp-http", owner="alice")
        _claim(manager, custody="A", **http)
        clock.advance(5)
        _release(manager, session=self.HTTP_ALICE, owner="alice")
        clock.advance(5)
        b = _claim(manager, custody="B", agent="agent-b", **http)
        assert ClaimActor(self.HTTP_ALICE, owner="alice").holds(b)
        assert ClaimActor("mcp-http:9-9:alice", owner="alice").holds(b)
        _act(manager, "pi-1", self.HTTP_ALICE, "power_cycle")
        clock.advance(5)
        _release(manager, session=self.HTTP_ALICE, owner="alice")
        clock.advance(5)
        block = _custody(manager, "A")
        assert [h["custody_id"] for h in block["holders_since"]] == ["B"]
        assert block["actions_since"] == []  # B's cycle is B's

    def test_baseline_pruned_by_the_real_sweep(self, manager, clock):
        _claim(manager, custody="me")
        clock.advance(5)
        _release(manager)
        clock.advance(31 * 86400)
        manager.sweep_claims(grace_seconds=60, prune_after_days=30)
        block = _custody(manager, "me")
        assert block["baseline"] is None
        assert block["history_complete"] is False
        assert block["activity_since_your_release"] is True

    def test_baseline_just_inside_the_horizon(self, manager, clock):
        _claim(manager, custody="me")
        clock.advance(5)
        _release(manager)
        clock.advance(30 * 86400 - 10)
        block = _custody(manager, "me")
        assert block["history_complete"] is True
        assert block["activity_since_your_release"] is False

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

    def test_holder_action_after_its_deadline_counts(self, manager, clock):
        _claim(manager, custody="me", seconds=60)
        clock.advance(120)  # past the deadline, inside the grace, not swept
        _act(manager, "pi-1", MCP_A, "power_off")
        clock.advance(500)
        manager.expire_stale_claims(grace_seconds=60)
        assert _custody(manager, "me")["actions_since"] == [
            {"actor": MCP_A, "counts": {"power_off": 1}}
        ]

    @pytest.mark.parametrize(
        "field, limit", [("summary", 2048), ("functional_state", 1024)]
    )
    def test_three_byte_characters(self, field, limit):
        ReleaseStatement(**{field: "€" * (limit // 3)})
        with pytest.raises(InvalidReleaseStatementError):
            ReleaseStatement(**{field: "€" * (limit // 3 + 1)})

    def test_whitespace_stripped_before_measuring(self):
        statement = ReleaseStatement(summary="   " + "a" * 2048 + "\n\n")
        assert len(statement.summary) == 2048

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

    def test_since_now_is_unchanged(self, manager, clock):
        _act(manager, "pi-1", "cli:john", "power_on")
        clock.advance(1)
        block = _custody(manager, "anyone", since=timeutil.iso(timeutil.now()))
        assert block["activity_since_your_release"] is False

    def test_claims_off_actions_only(self, manager, clock):
        t0 = timeutil.now()
        clock.advance(10)
        _act(manager, "pi-1", "cli:john", "power_cycle")
        block = _custody(manager, "cli:john", since=t0)
        assert block["holders_since"] == []
        assert block["actions_since"] == [
            {"actor": "cli:john", "counts": {"power_cycle": 1}}
        ]

    def test_real_v15_database_upgrades(self, tmp_path, clock):
        """A database with the v15 code's own schema (vendored), with a
        second-precision release, upgrades and reports custody."""
        path = _v15_database(tmp_path)
        now = timeutil.now()
        released = timeutil.to_db_s(now - timedelta(days=1))
        conn = sqlite3.connect(path)
        conn.execute("INSERT INTO sbcs (name) VALUES ('pi')")
        conn.execute(
            "INSERT INTO claims (sbc_id, agent_name, session_id, session_kind,"
            " reason, duration_seconds, acquired_at, expires_at, released_at,"
            " release_reason, released_by)"
            " VALUES (1, 'john', 'cli-john@lab', 'cli', 'r', 3600, ?, ?, ?,"
            " 'released', 'john')",
            (
                timeutil.to_db(now - timedelta(days=1, hours=1)),
                timeutil.to_db(now + timedelta(days=1)),
                released,
            ),
        )
        conn.execute(
            "INSERT INTO audit_log (action, entity_type, entity_id, entity_name,"
            " logged_at, actor, source)"
            " VALUES ('power_cycle', 'sbc', 1, 'pi', ?, 'web:bob', 'web')",
            (timeutil.to_db_ms(now - timedelta(hours=2)),),
        )
        conn.commit()
        conn.close()
        m = ResourceManager(get_database(path))
        block = m.get_custody("pi", "cli:john", full=True)
        assert block["baseline"] == timeutil.iso(timeutil.from_db(released))
        assert block["history_complete"] is True
        assert block["actions_since"] == [
            {"actor": "web:bob", "counts": {"power_cycle": 1}}
        ]


# ---------------------------------------------------------------------------
# Review round 2
# ---------------------------------------------------------------------------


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

    def test_explicit_129_characters_still_refused(self, manager, clock):
        with pytest.raises(InvalidCustodyIdError, match="129 characters"):
            _claim(manager, custody="x" * 129)
        assert manager.get_active_claim("pi-1") is None

    @pytest.mark.parametrize("value", ["", "   ", "a\x00b", "a​b", 7])
    def test_invalid_default_refused(self, manager, clock, value):
        with pytest.raises(InvalidCustodyIdError):
            manager.claim_sbc(
                "pi-1", "a", MCP_A, "mcp-stdio", 60, "r", default_custody_id=value
            )
        assert manager.get_active_claim("pi-1") is None

    def test_default_custody_id_is_keyword_only(self, manager, clock):
        args = ("pi-1", "a", MCP_A, "mcp-stdio", 60, "r", None, 60, None)
        with pytest.raises(TypeError):
            manager.claim_sbc(*args, "fixed", None, "derived")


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


class TestVendoredV15Schema:
    def test_fixture_is_schema_v15(self, tmp_path):
        path = _v15_database(tmp_path)
        conn = sqlite3.connect(path)
        try:
            (version,) = conn.execute(
                "SELECT MAX(version) FROM schema_version"
            ).fetchone()
            columns = {r[1] for r in conn.execute("PRAGMA table_info(claims)")}
        finally:
            conn.close()
        assert version == 15
        assert "custody_id" not in columns

    def test_check_constraint_after_the_upgrade(self, tmp_path, clock):
        m = ResourceManager(get_database(_v15_database(tmp_path)))
        m.create_sbc(name="pi")
        m.claim_sbc("pi", "a", MCP_A, "mcp-stdio", 60, "r")
        with pytest.raises(sqlite3.IntegrityError):
            with m.db.connect() as conn:
                conn.execute("UPDATE claims SET release_functional = 'maybe'")


class TestSharedMcpHttpSession:
    """Two MCP HTTP connections under one user share one claim session ID
    (D015). An action is tied to a claim by the claim checks' rule, not by
    custody id, so session B's action during A's claim is A's."""

    S = "mcp-http:1-1:alice"

    def _claim_as(self, manager, custody):
        _claim(manager, session=self.S, kind="mcp-http", owner="alice", custody=custody)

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


class TestSnapshot:
    """get_custody reads claims, the board's hardware and the activity rows
    in one read transaction."""

    def test_a_write_between_its_queries_is_not_half_seen(
        self, manager, clock, monkeypatch
    ):
        _claim(manager, custody="me")
        clock.advance(1)
        _release(manager)
        clock.advance(1)
        board_claims = ResourceManager._board_claims

        def then_another_process_writes(self, sbc_id):
            result = board_claims(self, sbc_id)
            conn = sqlite3.connect(self.db.db_path)
            conn.execute(
                "INSERT INTO audit_log (action, entity_type, entity_id,"
                " entity_name, logged_at, actor, source)"
                " VALUES ('power_off', 'sbc', ?, 'pi-1', ?, 'cli:eve', 'cli')",
                (sbc_id, timeutil.to_db_ms(timeutil.now())),
            )
            conn.commit()
            conn.close()
            return result

        monkeypatch.setattr(
            ResourceManager, "_board_claims", then_another_process_writes
        )
        assert _custody(manager, "me", full=True)["actions_since"] == []
        monkeypatch.undo()
        assert _custody(manager, "me", full=True)["actions_since"] == [
            {"actor": "cli:eve", "counts": {"power_off": 1}}
        ]

    def test_snapshot_is_read_only_and_nests(self, manager):
        with manager.db.snapshot() as outer:
            with manager.db.snapshot() as inner, manager.db.connect() as conn:
                assert inner is outer and conn is outer
            assert manager.get_sbc_by_name("pi-1") is not None
            with pytest.raises(sqlite3.OperationalError, match="readonly"):
                manager.db.execute_modify("UPDATE sbcs SET name = 'x'")
        # Outside, connections are their own again.
        assert manager.db.execute_modify("UPDATE sbcs SET status = status") == 2


class TestClaimActorForActivity:
    """One rule ties an activity-log actor to a claim: the ClaimActor its
    front end builds for claim checks."""

    @pytest.mark.parametrize(
        "actor, session, owner",
        [
            ("mcp-stdio:1-1", "mcp-stdio:1-1", None),
            ("mcp-http:1-1", "mcp-http:1-1", None),
            ("mcp-http:1-1:alice", "mcp-http:1-1:alice", "alice"),
            ("api:alice", "web:alice", "alice"),
            ("web:alice", "web:alice", "alice"),
            ("api:anonymous", "web:anonymous", None),
            ("internal", "internal", None),
            ("daemon:monitor", "daemon:monitor", None),
            ("", "", None),
            (None, "", None),
        ],
    )
    def test_per_surface(self, actor, session, owner):
        assert ClaimActor.for_activity(actor) == ClaimActor(session, owner)

    def test_cli(self):
        assert ClaimActor.for_activity("cli:john") == ClaimActor(cli_session_id("john"))
        assert cli_session_id("john", "lab") == "cli-john@lab"

    def test_cli_claim_from_another_host_is_not_matched(self):
        """The actor has no host: a CLI claim counts as the CLI user's on
        this host only, as the CLI's own claim checks do."""
        claim = Claim(session_id="cli-john@elsewhere", session_kind="cli")
        assert not actor_holds_claim("cli:john", claim)

    def test_agrees_with_the_cli(self):
        from labctl import cli

        built = cli._cli_claim_actor()
        recorded = f"cli:{cli._cli_user()}"  # cli.main's audit context
        derived = ClaimActor.for_activity(recorded)
        assert (derived.session_id, derived.owner) == (built.session_id, built.owner)

    @pytest.mark.parametrize(
        "session_id, user",
        [("mcp-stdio:9-9", None), ("mcp-http:9-9", None), ("mcp-http:9-9", "alice")],
    )
    def test_agrees_with_mcp(self, monkeypatch, session_id, user):
        mcp_server = pytest.importorskip("labctl.mcp_server")
        monkeypatch.setattr(mcp_server, "_SESSION_ID", session_id)
        monkeypatch.setattr(mcp_server, "_authenticated_user", lambda: user)
        built = mcp_server._caller_actor()
        # mcp_server records each tool call as _get_session_id().
        derived = ClaimActor.for_activity(mcp_server._get_session_id())
        assert (derived.session_id, derived.owner) == (built.session_id, built.owner)

    @pytest.mark.parametrize(
        "auth, path, headers, login",
        [
            (True, "/api/sbcs", {"X-API-Key": "alice-key-0123456789"}, None),
            (True, "/", {}, "alice"),
            (False, "/api/sbcs", {}, None),
        ],
    )
    def test_agrees_with_rest_and_web(self, tmp_path, auth, path, headers, login):
        pytest.importorskip("flask")
        from flask import session

        from labctl.core.config import AuthConfig, Config, UserConfig
        from labctl.web.app import create_app
        from labctl.web.claims import web_actor

        users = [UserConfig(username="alice", api_key="alice-key-0123456789")]
        config = Config(
            database_path=tmp_path / "web.db",
            auth=AuthConfig(enabled=auth, secret_key="s", users=users),
        )
        app = create_app(config)
        with app.test_request_context(path, headers=headers):
            if login:
                session["user"] = login
            app.preprocess_request()
            try:
                built = web_actor()
                derived = ClaimActor.for_activity(audit.current_actor())
            finally:
                app.do_teardown_request()
        assert (derived.session_id, derived.owner) == (built.session_id, built.owner)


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
        "holders_more + actions_more": 92,
        "actions_since": 262,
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
        return {"actor": fill * 300, "counts": counts, "via": fill * 300}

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
        )
        holder = block["holders_since"][0]
        holder["observed"]["relays_more"] = 10**10 - 1  # ten digits
        more = "+9999999999 more: get_custody"
        measured = {
            "head": sum(self._kv(k, v) for k, v in self._head().items()),
            "warning": self._kv("warning", block["warning"]),
            "holders_since": self._kv("holders_since", [holder]),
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

    @pytest.mark.parametrize("digits", [10, 13])
    @pytest.mark.parametrize("fill", FILLS)
    def test_compact_worst_case_fits(self, fill, digits):
        claim = self._claim(fill)
        block = compact_block(
            self._head(),
            claim,
            {7: self.T},
            [claim] * 9,
            [self._action(fill, digits)] * 3,
            claim.release_fingerprint,
        )
        assert _size(block) <= CUSTODY_COMPACT_MAX_BYTES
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


class TestCriticRound2:
    """Adopted from the round-2 review (adapted)."""

    def test_baseline_older_than_activity_but_kept_claim(self, manager, clock):
        _claim(manager, custody="me")
        clock.advance(5)
        _release(manager)
        clock.advance(40 * 86400)
        manager.sweep_claims(grace_seconds=60, prune_after_days=90)
        block = manager.get_custody("pi-1", "me", retention_days=90)
        assert block["baseline"] is not None
        assert block["history_complete"] is False
        assert block["activity_since_your_release"] is True

    def test_holder_of_sharing_board_acts_counts_here(self, manager, clock):
        for name in ("pi-1", "pi-2"):
            manager.assign_power_plug(
                manager.get_sbc_by_name(name).id, PlugType.KASA, "10.0.0.5", 3
            )
        _claim(manager, custody="me")
        clock.advance(5)
        _release(manager)
        clock.advance(5)
        bob = cli_session_id("bob")
        _claim(manager, sbc="pi-2", session=bob, kind="cli", custody="b")
        _act(manager, "pi-2", "cli:bob", "power_off")
        clock.advance(5)
        block = manager.get_custody("pi-1", "me", full=True)
        assert block["activity_since_your_release"] is True
        assert block["actions_since"] == [
            {"actor": "cli:bob", "counts": {"power_off": 1}, "via": "pi-2"}
        ]

    @pytest.mark.parametrize("ch, n", [("😀", 512), ("é", 1024), ("a", 2048)])
    def test_summary_byte_boundary(self, ch, n):
        assert ReleaseStatement(summary=ch * n).summary == ch * n
        with pytest.raises(InvalidReleaseStatementError) as e:
            ReleaseStatement(summary=ch * n + "a")
        assert e.value.field == "summary"

    def test_fingerprint_bytes_multibyte_boundary(self):
        v = "é" * ((2048 - 8) // 2)  # {"k":"<v>"}: 8 bytes besides v
        assert ReleaseStatement(fingerprint={"k": v}).fingerprint == {"k": v}
        with pytest.raises(InvalidReleaseStatementError):
            ReleaseStatement(fingerprint={"k": v + "a"})

    def test_fingerprint_roundtrip_multibyte(self, manager, clock):
        _claim(manager)
        fp = {"ключ": "значение😀"}
        _release(manager, fingerprint=fp)
        assert _custody(manager, "x", full=True)["last_fingerprint"] == fp

    def test_since_older_than_horizon(self, manager, clock):
        block = _custody(manager, "x", since=timeutil.now() - timedelta(days=31))
        assert block["history_complete"] is False
        assert block["activity_since_your_release"] is True

    def test_since_naive_is_utc(self, manager, clock):
        t = timeutil.now()
        clock.advance(5)
        _act(manager, "pi-1", "cli:j", "power_on")
        full = _custody(manager, "x", since=t.replace(tzinfo=None), full=True)
        assert full["actions_since"] == [{"actor": "cli:j", "counts": {"power_on": 1}}]

    def test_unchanged_since_mode_someone_elses_nonfunctional(self, manager, clock):
        _claim(manager, session=MCP_B, agent="😀" * 128, custody="bob")
        clock.advance(1)
        _release(manager, session=MCP_B, functional="no", functional_state="😀" * 256)
        clock.advance(1)
        block = _custody(manager, "me", since=timeutil.now())
        assert block["activity_since_your_release"] is False
        assert len(json.dumps(block)) < CUSTODY_UNCHANGED_MAX_CHARS, block
        assert block["warning"].startswith("last holder released it as not")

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

    def test_forbidden_only_is_no_activity(self, manager, clock):
        _claim(manager, custody="me")
        clock.advance(1)
        _release(manager)
        clock.advance(1)
        _act(manager, "pi-1", "api:eve", "power_off", result="forbidden")
        assert _custody(manager, "me")["activity_since_your_release"] is False

    def test_tie_release_and_next_claim(self, manager, clock):
        _claim(manager, custody="me")
        _release(manager)
        _claim(manager, session=MCP_B, custody="bob")
        _release(manager, session=MCP_B)
        block = _custody(manager, "me", full=True)
        assert [h["custody_id"] for h in block["holders_since"]] == ["bob"]
