"""Custody phase 2 (#86, spec #84 §7): the acknowledgement before
claiming, on every surface.

One rule (ResourceManager.claim_sbc's gate), translated by MCP
``claim_sbc(acknowledge_nonfunctional=...)``, ``labctl claim
--acknowledge-nonfunctional`` and ``POST /api/claims/<sbc>``; the setting
through MCP ``update_sbc``, ``labctl edit``, ``PUT /api/sbcs/<sbc>``, the
web edit form and ``labctl export``/``import``; and the web detail page's
"last released not functional" state.
"""

import json
from unittest.mock import patch

import pytest

from labctl.core import audit
from labctl.core.manager import ResourceManager, get_manager
from labctl.core.models import ReleaseStatement
from tests.integration.test_custody_surfaces import (
    _call_mcp,
    _expire,
    _rest_client,
    _run_cli,
    _write_config,
)
from tests.integration.test_web_claim_enforcement import BOT, BOT2, OP, _make

pytest.importorskip("mcp")

BREAKER = "mcp-stdio:breaker"
MCP = "mcp-stdio:surfaces"
STATE = "u-boot hangs after the new DTB"


@pytest.fixture
def env(tmp_path):
    db, cfg = _write_config(tmp_path)
    manager = get_manager(db)
    for name in ("a", "b"):
        manager.create_sbc(name=name)
    return manager, cfg


def _break(manager, sbc="a", session=BREAKER, functional="no"):
    """``session`` claims ``sbc`` and releases it with ``functional``."""
    claim = manager.claim_sbc(
        sbc,
        "breaker",
        session,
        "mcp-stdio",
        600,
        "flash a kernel",
        grace_seconds=0,
        acknowledge_nonfunctional=True,
    )
    manager.release_claim(
        sbc,
        session,
        statement=ReleaseStatement(functional=functional, functional_state=STATE),
    )
    return claim


def _on(manager, sbc="a", value=True):
    manager.update_sbc(manager.get_sbc_by_name(sbc).id, custody_ack_required=value)


def _events(manager, action=None):
    rows = audit.query_events(manager.db, limit=500, order_desc=False)
    for row in rows:
        row["details"] = json.loads(row["details"]) if row["details"] else None
    return [r for r in rows if action is None or r["action"] == action]


def _activity(manager):
    """Every activity row without id and time."""
    return [
        tuple(r)
        for r in manager.db.execute(
            "SELECT action, entity_type, entity_name, result, actor, source,"
            " agent, details FROM audit_log ORDER BY id"
        )
    ]


def _claims(manager):
    return [dict(r) for r in manager.db.execute("SELECT * FROM claims ORDER BY id")]


LAST_RELEASE_KEYS = {
    "claim_id",
    "agent_name",
    "custody_id",
    "released_at",
    "functional_state",
}


def _check_last_release(body, broken):
    assert set(body["last_release"]) == LAST_RELEASE_KEYS
    assert body["last_release"]["claim_id"] == broken.id
    assert body["last_release"]["agent_name"] == "breaker"
    assert body["last_release"]["custody_id"] == broken.custody_id
    assert body["last_release"]["functional_state"] == STATE
    assert body["last_release"]["released_at"].endswith("Z")


def _check_refusal_row(manager, broken, attempted):
    [row] = _events(manager, "claim_refused")
    assert row["result"] == "forbidden"
    assert row["entity_name"] == "a"
    assert row["details"] == {
        "reason": "nonfunctional_unacknowledged",
        "attempted": attempted,
        "released_claim": broken.id,
    }


def _check_ack_row(manager, broken):
    row = _events(manager, "claim")[-1]
    assert row["details"]["acknowledged_nonfunctional"] is True
    assert row["details"]["released_claim"] == broken.id
    assert "acknowledged the last release as not functional" in (
        row["details"]["message"]
    )


# ===================================================================== MCP


class TestMcp:
    def test_refused_without(self, env):
        manager, cfg = env
        broken = _break(manager)
        _on(manager)
        before = _claims(manager)
        r = _call_mcp(manager, cfg, "claim_sbc", sbc_name="a")
        assert r["error"] == "nonfunctional_unacknowledged", r
        assert set(r) == {"error", "message", "sbc_name", "last_release", "custody"}
        assert r["sbc_name"] == "a"
        assert "acknowledge_nonfunctional=true" in r["message"]
        assert STATE in r["message"] and "'breaker'" in r["message"]
        _check_last_release(r, broken)
        # The custody block a successful claim would have had: the breaker's
        # release shows as a holder since (this session never held it).
        assert r["custody"]["activity_since_your_release"] is True
        [holder] = r["custody"]["holders_since"]
        assert holder["custody_id"] == broken.custody_id
        assert _claims(manager) == before
        _check_refusal_row(manager, broken, "claim_sbc")

    def test_succeeds_with(self, env):
        manager, cfg = env
        broken = _break(manager)
        _on(manager)
        r = _call_mcp(
            manager, cfg, "claim_sbc", sbc_name="a", acknowledge_nonfunctional=True
        )
        assert r["status"] == "claimed", r
        assert r["acknowledged_nonfunctional"] is True
        assert "custody" in r
        _check_ack_row(manager, broken)
        assert _events(manager, "claim_refused") == []

    def test_flag_not_needed_adds_nothing(self, env):
        manager, cfg = env
        _break(manager, functional="yes")
        _on(manager)
        r = _call_mcp(
            manager, cfg, "claim_sbc", sbc_name="a", acknowledge_nonfunctional=True
        )
        assert r["status"] == "claimed"
        assert "acknowledged_nonfunctional" not in r
        assert (
            "acknowledged_nonfunctional" not in _events(manager, "claim")[-1]["details"]
        )

    @pytest.mark.parametrize("functional", ["yes", "unknown"])
    def test_yes_unknown_not_refused(self, env, functional):
        manager, cfg = env
        _break(manager, functional=functional)
        _on(manager)
        r = _call_mcp(manager, cfg, "claim_sbc", sbc_name="a")
        assert r["status"] == "claimed", r

    def test_already_claimed_not_refused(self, env):
        manager, cfg = env
        _break(manager)
        _on(manager)
        first = _call_mcp(
            manager, cfg, "claim_sbc", sbc_name="a", acknowledge_nonfunctional=True
        )
        assert first["status"] == "claimed"
        again = _call_mcp(manager, cfg, "claim_sbc", sbc_name="a")
        assert again["status"] == "already_claimed", again
        assert "acknowledged_nonfunctional" not in again

    def test_own_expired_claim_re_claim_needs_it(self, env):
        manager, cfg = env
        broken = _break(manager)
        _on(manager)
        _call_mcp(
            manager, cfg, "claim_sbc", sbc_name="a", acknowledge_nonfunctional=True
        )
        _expire(manager, "a")
        r = _call_mcp(manager, cfg, "claim_sbc", sbc_name="a")
        assert r["error"] == "nonfunctional_unacknowledged", r
        _check_last_release(r, broken)
        r = _call_mcp(
            manager, cfg, "claim_sbc", sbc_name="a", acknowledge_nonfunctional=True
        )
        assert r["status"] == "claimed" and r["acknowledged_nonfunctional"] is True

    def test_lapse_between_lookup_and_renew_is_gated(self, env):
        """claim_sbc's "it lapsed between the two calls" path (renew finds
        no claim, so it claims afresh) goes through the gate too."""
        from labctl.core.models import ClaimNotFoundError

        manager, cfg = env
        broken = _break(manager)
        _on(manager)
        _call_mcp(
            manager, cfg, "claim_sbc", sbc_name="a", acknowledge_nonfunctional=True
        )

        def lapsed(*args, **kwargs):
            _expire(manager, "a")
            raise ClaimNotFoundError("lapsed")

        with patch.object(ResourceManager, "renew_claim", side_effect=lapsed):
            r = _call_mcp(manager, cfg, "claim_sbc", sbc_name="a")
        assert r["error"] == "nonfunctional_unacknowledged", r
        _check_refusal_row(manager, broken, "claim_sbc")

    def test_setting_off_never_refused_and_old_clients(self, env):
        manager, cfg = env
        _break(manager)
        r = _call_mcp(manager, cfg, "claim_sbc", sbc_name="a")
        assert r["status"] == "claimed", r
        assert "acknowledged_nonfunctional" not in r
        assert _events(manager, "claim_refused") == []

    def test_custody_failure_leaves_the_refusal(self, env):
        manager, cfg = env
        broken = _break(manager)
        _on(manager)
        with patch.object(
            ResourceManager, "get_custody", side_effect=RuntimeError("db gone")
        ):
            r = _call_mcp(manager, cfg, "claim_sbc", sbc_name="a")
        assert r["error"] == "nonfunctional_unacknowledged"
        assert r["custody"] == {"error": "custody_unavailable", "message": "db gone"}
        _check_last_release(r, broken)
        _check_refusal_row(manager, broken, "claim_sbc")

    def test_refusal_reports_for_given_custody_id_and_remembers_nothing(self, env):
        from labctl import mcp_server

        manager, cfg = env
        _break(manager)
        _on(manager)
        with patch.object(
            ResourceManager, "get_custody", wraps=manager.get_custody
        ) as spy:
            r = _call_mcp(manager, cfg, "claim_sbc", sbc_name="a", custody_id="task-42")
        assert r["error"] == "nonfunctional_unacknowledged"
        assert spy.call_args.args[:2] == ("a", "task-42")
        assert mcp_server._GIVEN_CUSTODY_IDS == {}

    def test_failed_lookup_fails_closed(self, env):
        manager, cfg = env
        _break(manager)
        _on(manager)
        with patch.object(
            ResourceManager, "_last_statement", side_effect=RuntimeError("io")
        ):
            with pytest.raises(RuntimeError):
                _call_mcp(manager, cfg, "claim_sbc", sbc_name="a")
        assert manager.get_open_claim("a") is None
        assert _events(manager, "claim_refused") == []

    @pytest.mark.parametrize("bad", ["true", 1, None])
    def test_invalid_flag(self, env, bad):
        manager, cfg = env
        r = _call_mcp(
            manager, cfg, "claim_sbc", sbc_name="a", acknowledge_nonfunctional=bad
        )
        assert r["error"] == "invalid_acknowledge_nonfunctional", r
        assert manager.get_open_claim("a") is None

    def test_update_sbc_sets_clears_and_validates(self, env):
        manager, cfg = env
        r = json.loads(
            _call_mcp_text(
                manager, cfg, "update_sbc", name="a", custody_ack_required=True
            )
        )
        assert r["updated"]["custody_ack_required"] is True
        assert manager.get_sbc_by_name("a").custody_ack_required is True
        r = json.loads(
            _call_mcp_text(manager, cfg, "update_sbc", name="a", description="x")
        )
        assert r["updated"]["custody_ack_required"] is True  # left as it was
        r = json.loads(
            _call_mcp_text(
                manager, cfg, "update_sbc", name="a", custody_ack_required=False
            )
        )
        assert r["updated"]["custody_ack_required"] is False
        r = json.loads(
            _call_mcp_text(
                manager, cfg, "update_sbc", name="a", custody_ack_required="yes"
            )
        )
        assert r["error"] == "invalid_custody_ack_required"
        assert manager.get_sbc_by_name("a").custody_ack_required is False

    def test_update_sbc_is_claim_checked(self, env):
        manager, cfg = env
        manager.claim_sbc("a", "other", "mcp-stdio:other", "mcp-stdio", 600, "mine")
        r = json.loads(
            _call_mcp_text(
                manager, cfg, "update_sbc", name="a", custody_ack_required=True
            )
        )
        assert r["error"] == "sbc_claimed", r
        assert manager.get_sbc_by_name("a").custody_ack_required is False

    def test_sbc_resource_shows_setting(self, env):
        manager, cfg = env
        _on(manager)
        sbcs = json.loads(_call_mcp_text(manager, cfg, "list_sbcs"))
        assert {s["name"]: s["custody_ack_required"] for s in sbcs} == {
            "a": True,
            "b": False,
        }

    def test_tool_description(self):
        from labctl import mcp_server

        doc = mcp_server.claim_sbc.__doc__
        assert "acknowledge_nonfunctional" in doc
        assert "nonfunctional_unacknowledged" in doc
        assert "custody_ack_required" in mcp_server.update_sbc.__doc__


def _call_mcp_text(manager, cfg, tool, **kw):
    """A tool or resource that may answer with plain text."""
    from labctl import mcp_server
    from tests.integration.test_custody_surfaces import _mcp_patches

    p = _mcp_patches(manager, cfg)
    with p[0], p[1], p[2], p[3], p[4]:
        return getattr(mcp_server, tool)(**kw)


# ===================================================================== CLI


class TestCli:
    def test_refused_without(self, env):
        manager, cfg = env
        broken = _break(manager)
        _on(manager)
        res = _run_cli(cfg, "claim", "a", "-r", "x", "-d", "5m")
        assert res.exit_code == 1, res.output
        assert "--acknowledge-nonfunctional" in res.output
        assert "was last released as not functional by 'breaker'" in res.output
        assert STATE in res.output
        assert "Hint:" in res.output
        assert "Custody: activity recorded" in res.output
        assert "Claimed" not in res.output
        assert manager.get_open_claim("a") is None
        _check_refusal_row(manager, broken, "labctl claim")

    def test_succeeds_with(self, env):
        manager, cfg = env
        broken = _break(manager)
        _on(manager)
        res = _run_cli(
            cfg, "claim", "a", "-r", "x", "-d", "5m", "--acknowledge-nonfunctional"
        )
        assert res.exit_code == 0, res.output
        lines = res.output.splitlines()
        assert lines[0].startswith("Claimed 'a' as ")
        assert lines[1].startswith("Acknowledged: ")
        _check_ack_row(manager, broken)

    def test_flag_not_needed_prints_nothing_more(self, env):
        manager, cfg = env
        _break(manager, functional="yes")
        _on(manager)
        res = _run_cli(
            cfg, "claim", "a", "-r", "x", "-d", "5m", "--acknowledge-nonfunctional"
        )
        assert res.exit_code == 0, res.output
        assert "Acknowledged" not in res.output

    @pytest.mark.parametrize("functional", ["yes", "unknown"])
    def test_yes_unknown_not_refused(self, env, functional):
        manager, cfg = env
        _break(manager, functional=functional)
        _on(manager)
        res = _run_cli(cfg, "claim", "a", "-r", "x", "-d", "5m")
        assert res.exit_code == 0, res.output

    def test_own_claim_is_not_a_refusal(self, env):
        manager, cfg = env
        _break(manager)
        _on(manager)
        res = _run_cli(
            cfg, "claim", "a", "-r", "x", "-d", "5m", "--acknowledge-nonfunctional"
        )
        assert res.exit_code == 0, res.output
        res = _run_cli(cfg, "claim", "a", "-r", "x", "-d", "5m")
        assert res.exit_code == 1
        assert "you already hold the claim" in res.output
        assert _events(manager, "claim_refused") == []

    def test_own_expired_claim_re_claim_needs_it(self, env):
        manager, cfg = env
        _break(manager)
        _on(manager)
        _run_cli(
            cfg, "claim", "a", "-r", "x", "-d", "5m", "--acknowledge-nonfunctional"
        )
        _expire(manager, "a")
        res = _run_cli(cfg, "claim", "a", "-r", "x", "-d", "5m")
        assert res.exit_code == 1
        assert "--acknowledge-nonfunctional" in res.output

    def test_custody_failure_leaves_the_refusal(self, env):
        manager, cfg = env
        broken = _break(manager)
        _on(manager)
        with patch.object(
            ResourceManager, "get_custody", side_effect=RuntimeError("db gone")
        ):
            res = _run_cli(cfg, "claim", "a", "-r", "x", "-d", "5m")
        assert res.exit_code == 1
        assert "Custody unavailable: db gone" in res.output
        assert "--acknowledge-nonfunctional" in res.output
        _check_refusal_row(manager, broken, "labctl claim")

    def test_setting_off_output_identical(self, tmp_path, clock):
        """Setting off, after a no: the same output and records with and
        without the flag."""
        out = []
        start = clock.now
        for flag in ([], ["--acknowledge-nonfunctional"]):
            clock.now = start
            d = tmp_path / str(len(out))
            d.mkdir()
            db, cfg = _write_config(d)
            manager = get_manager(db)
            manager.create_sbc(name="a")
            _break(manager)
            res = _run_cli(cfg, "claim", "a", "-r", "x", "-d", "5m", *flag)
            assert res.exit_code == 0, res.output
            out.append((res.output, _activity(manager)))
        assert out[0] == out[1]

    def test_help(self, env):
        _, cfg = env
        res = _run_cli(cfg, "claim", "--help")
        assert "--acknowledge-nonfunctional" in res.output
        assert "acknowledgement" in res.output
        res = _run_cli(cfg, "edit", "--help")
        assert "--custody-ack-required / --no-custody-ack-required" in res.output

    def test_edit_sets_and_clears(self, env):
        manager, cfg = env
        res = _run_cli(cfg, "edit", "a", "--custody-ack-required")
        assert res.exit_code == 0, res.output
        assert manager.get_sbc_by_name("a").custody_ack_required is True
        res = _run_cli(cfg, "edit", "a", "--project", "p")
        assert manager.get_sbc_by_name("a").custody_ack_required is True
        res = _run_cli(cfg, "edit", "a", "--no-custody-ack-required")
        assert res.exit_code == 0, res.output
        assert manager.get_sbc_by_name("a").custody_ack_required is False
        updates = [r["details"]["message"] for r in _events(manager, "update")]
        assert updates[0].endswith("custody_ack_required=true")
        assert updates[-1].endswith("custody_ack_required=false")

    def test_edit_is_claim_checked(self, env):
        manager, cfg = env
        manager.claim_sbc("a", "other", "mcp-stdio:other", "mcp-stdio", 600, "mine")
        res = _run_cli(cfg, "edit", "a", "--custody-ack-required")
        assert res.exit_code == 1
        assert manager.get_sbc_by_name("a").custody_ack_required is False

    def test_info_shows_setting(self, env):
        manager, cfg = env
        res = _run_cli(cfg, "info", "a")
        assert "Custody:     no acknowledgement required to claim" in res.output
        _on(manager)
        res = _run_cli(cfg, "info", "a")
        assert "--acknowledge-nonfunctional" in res.output

    def test_export_import_round_trip(self, env, tmp_path):
        manager, cfg = env
        _on(manager)
        out = tmp_path / "lab.yaml"
        res = _run_cli(cfg, "export", "-o", str(out))
        assert res.exit_code == 0, res.output
        text = out.read_text()
        assert text.count("custody_ack_required") == 1  # only where on

        (tmp_path / "other").mkdir()
        db2, cfg2 = _write_config(tmp_path / "other")
        res = _run_cli(cfg2, "import", str(out))
        assert res.exit_code == 0, res.output
        other = get_manager(db2)
        assert other.get_sbc_by_name("a").custody_ack_required is True
        assert other.get_sbc_by_name("b").custody_ack_required is False

    def test_import_update_applies_and_validates(self, env, tmp_path):
        manager, cfg = env
        f = tmp_path / "in.json"
        f.write_text(
            json.dumps(
                {
                    "sbcs": [
                        {"name": "a", "custody_ack_required": True},
                        {"name": "b", "custody_ack_required": "yes"},
                    ]
                }
            )
        )
        res = _run_cli(cfg, "import", "--update", str(f))
        assert res.exit_code == 0, res.output
        assert manager.get_sbc_by_name("a").custody_ack_required is True
        assert manager.get_sbc_by_name("b").custody_ack_required is False
        assert "custody_ack_required must be true or false" in res.output
        f.write_text(json.dumps({"sbcs": [{"name": "a"}]}))
        _run_cli(cfg, "import", "--update", str(f))
        assert manager.get_sbc_by_name("a").custody_ack_required is True
        f.write_text(
            json.dumps({"sbcs": [{"name": "a", "custody_ack_required": False}]})
        )
        _run_cli(cfg, "import", "--update", str(f))
        assert manager.get_sbc_by_name("a").custody_ack_required is False


# ==================================================================== REST


class TestRest:
    def test_refused_without(self, env):
        manager, cfg = env
        broken = _break(manager)
        _on(manager)
        client = _rest_client(cfg)
        resp = client.post("/api/claims/a", json={"reason": "r"})
        assert resp.status_code == 409, resp.data
        body = resp.get_json()
        assert set(body) == {"error", "message", "sbc_name", "last_release", "custody"}
        assert body["error"] == "nonfunctional_unacknowledged"
        assert '"acknowledge_nonfunctional": true' in body["message"]
        _check_last_release(body, broken)
        assert body["custody"]["activity_since_your_release"] is True
        assert manager.get_open_claim("a") is None
        _check_refusal_row(manager, broken, "POST /api/claims/a")

    def test_succeeds_with(self, env):
        manager, cfg = env
        broken = _break(manager)
        _on(manager)
        client = _rest_client(cfg)
        resp = client.post(
            "/api/claims/a", json={"reason": "r", "acknowledge_nonfunctional": True}
        )
        assert resp.status_code == 201, resp.data
        body = resp.get_json()
        assert body["acknowledged_nonfunctional"] is True
        assert body["status"] == "claimed"
        _check_ack_row(manager, broken)

    def test_flag_false_or_not_needed(self, env):
        manager, cfg = env
        _break(manager, functional="yes")
        _on(manager)
        client = _rest_client(cfg)
        resp = client.post(
            "/api/claims/a", json={"reason": "r", "acknowledge_nonfunctional": True}
        )
        assert resp.status_code == 201
        assert "acknowledged_nonfunctional" not in resp.get_json()

    @pytest.mark.parametrize("functional", ["yes", "unknown"])
    def test_yes_unknown_not_refused(self, env, functional):
        manager, cfg = env
        _break(manager, functional=functional)
        _on(manager)
        resp = _rest_client(cfg).post("/api/claims/a", json={"reason": "r"})
        assert resp.status_code == 201, resp.data

    def test_already_claimed_not_refused(self, tmp_path):
        _, client, manager = _make(tmp_path)
        manager.create_sbc(name="d")
        _break(manager, sbc="d")
        _on(manager, "d")
        resp = client.post(
            "/api/claims/d", json={"acknowledge_nonfunctional": True}, headers=BOT
        )
        assert resp.status_code == 201, resp.data
        resp = client.post("/api/claims/d", json={}, headers=BOT)
        assert resp.status_code == 409
        assert resp.get_json()["error"] == "already_claimed"
        # Another user: the claim conflict, not the acknowledgement.
        resp = client.post("/api/claims/d", json={}, headers=BOT2)
        assert resp.status_code == 409
        assert resp.get_json()["error"] == "sbc_claimed"

    def test_own_expired_claim_re_claim_needs_it(self, tmp_path):
        _, client, manager = _make(tmp_path)
        manager.create_sbc(name="d")
        _break(manager, sbc="d")
        _on(manager, "d")
        client.post(
            "/api/claims/d", json={"acknowledge_nonfunctional": True}, headers=OP
        )
        _expire(manager, "d")
        resp = client.post("/api/claims/d", json={}, headers=OP)
        assert resp.status_code == 409
        assert resp.get_json()["error"] == "nonfunctional_unacknowledged"

    def test_setting_off_identical(self, tmp_path, clock):
        out = []
        start = clock.now
        for body in (
            {"reason": "r"},
            {"reason": "r", "acknowledge_nonfunctional": True},
        ):
            clock.now = start
            d = tmp_path / str(len(out))
            d.mkdir()
            db, cfg = _write_config(d)
            manager = get_manager(db)
            manager.create_sbc(name="a")
            _break(manager)
            resp = _rest_client(cfg).post("/api/claims/a", json=body)
            assert resp.status_code == 201
            out.append((resp.get_json(), _activity(manager)))
        assert out[0] == out[1]

    @pytest.mark.parametrize("bad", ["true", 1, 0, None, [], {}])
    def test_non_boolean_refused(self, env, bad):
        manager, cfg = env
        resp = _rest_client(cfg).post(
            "/api/claims/a", json={"acknowledge_nonfunctional": bad}
        )
        assert resp.status_code == 400
        body = resp.get_json()
        assert body["error"] == "invalid_acknowledge_nonfunctional"
        assert body["field"] == "acknowledge_nonfunctional"
        assert manager.get_open_claim("a") is None

    def test_form_body_carrying_it_refused(self, env):
        manager, cfg = env
        client = _rest_client(cfg)
        resp = client.post(
            "/api/claims/a",
            data="acknowledge_nonfunctional=true",
            content_type="application/x-www-form-urlencoded",
        )
        assert resp.status_code == 400, resp.data
        body = resp.get_json()
        assert body["error"] == "invalid_request" and body["field"] == "body"
        assert body["message"].startswith(
            "Send acknowledge_nonfunctional as JSON: a form body is not read."
        )
        resp = client.post(
            "/api/claims/a",
            data={"acknowledge_nonfunctional": "true"},
            content_type="multipart/form-data",
        )
        assert resp.status_code == 400
        assert manager.get_open_claim("a") is None

    def test_form_body_with_custody_id_message_unchanged(self, env):
        """Phase 1's message for a form carrying only custody_id."""
        manager, cfg = env
        resp = _rest_client(cfg).post(
            "/api/claims/a",
            data="custody_id=x",
            content_type="application/x-www-form-urlencoded",
        )
        assert resp.status_code == 400
        assert resp.get_json()["message"] == (
            "Send custody_id as JSON: a form body is not read. Nothing was claimed."
        )

    def test_json_sent_as_form_is_read(self, env):
        manager, cfg = env
        broken = _break(manager)
        _on(manager)
        resp = _rest_client(cfg).post(
            "/api/claims/a",
            data=json.dumps({"acknowledge_nonfunctional": True}),
            content_type="application/x-www-form-urlencoded",
        )
        assert resp.status_code == 201, resp.data
        _check_ack_row(manager, broken)

    def test_custody_failure_leaves_the_refusal(self, env):
        manager, cfg = env
        broken = _break(manager)
        _on(manager)
        with patch.object(
            ResourceManager, "get_custody", side_effect=RuntimeError("db gone")
        ):
            resp = _rest_client(cfg).post("/api/claims/a", json={})
        assert resp.status_code == 409
        assert resp.get_json()["custody"] == {
            "error": "custody_unavailable",
            "message": "db gone",
        }
        _check_refusal_row(manager, broken, "POST /api/claims/a")

    def test_sbc_get_and_put(self, env):
        manager, cfg = env
        client = _rest_client(cfg)
        assert client.get("/api/sbcs/a").get_json()["custody_ack_required"] is False
        resp = client.put("/api/sbcs/a", json={"custody_ack_required": True})
        assert resp.status_code == 200, resp.data
        assert resp.get_json()["custody_ack_required"] is True
        listed = client.get("/api/sbcs").get_json()["sbcs"]
        assert {s["name"]: s["custody_ack_required"] for s in listed} == {
            "a": True,
            "b": False,
        }
        resp = client.put("/api/sbcs/a", json={"description": "x"})
        assert resp.get_json()["custody_ack_required"] is True
        resp = client.put("/api/sbcs/a", json={"custody_ack_required": False})
        assert resp.get_json()["custody_ack_required"] is False

    @pytest.mark.parametrize("bad", ["true", 1, 0, [], {}])
    def test_sbc_put_non_boolean(self, env, bad):
        manager, cfg = env
        resp = _rest_client(cfg).put(
            "/api/sbcs/a", json={"custody_ack_required": bad, "description": "x"}
        )
        assert resp.status_code == 400
        assert resp.get_json()["error"] == "invalid_custody_ack_required"
        sbc = manager.get_sbc_by_name("a")
        assert sbc.custody_ack_required is False and sbc.description is None

    def test_sbc_put_is_claim_checked(self, tmp_path):
        _, client, manager = _make(tmp_path)
        manager.create_sbc(name="d")
        assert client.post("/api/claims/d", json={}, headers=BOT).status_code == 201
        resp = client.put(
            "/api/sbcs/d", json={"custody_ack_required": True}, headers=BOT2
        )
        assert resp.status_code == 409
        assert manager.get_sbc_by_name("d").custody_ack_required is False


# ===================================================================== web


class TestWeb:
    def _form(self, **extra):
        data = {
            "name": "a",
            "project": "",
            "description": "",
            "ssh_user": "root",
            "status": "",
        }
        data.update(extra)
        return data

    def test_edit_form_sets_clears_and_preserves(self, env):
        manager, cfg = env
        client = _rest_client(cfg)
        resp = client.post(
            "/sbc/a/edit",
            data=self._form(custody_ack_required_present="1", custody_ack_required="1"),
        )
        assert resp.status_code == 302
        assert manager.get_sbc_by_name("a").custody_ack_required is True
        # A form without the checkbox (no marker) leaves it.
        client.post("/sbc/a/edit", data=self._form(project="p"))
        assert manager.get_sbc_by_name("a").custody_ack_required is True
        # Saving other fields with the box still checked doesn't audit it.
        n = len(_events(manager, "update"))
        client.post(
            "/sbc/a/edit",
            data=self._form(
                project="q", custody_ack_required_present="1", custody_ack_required="1"
            ),
        )
        updates = _events(manager, "update")
        assert len(updates) == n + 1
        assert "custody_ack_required" not in updates[-1]["details"]["message"]
        # Unchecked: the marker alone.
        client.post("/sbc/a/edit", data=self._form(custody_ack_required_present="1"))
        assert manager.get_sbc_by_name("a").custody_ack_required is False
        assert _events(manager, "update")[-1]["details"]["message"].endswith(
            "custody_ack_required=false"
        )

    def test_edit_form_is_claim_checked(self, env):
        manager, cfg = env
        manager.claim_sbc("a", "other", "mcp-stdio:other", "mcp-stdio", 600, "mine")
        resp = _rest_client(cfg).post(
            "/sbc/a/edit",
            data=self._form(custody_ack_required_present="1", custody_ack_required="1"),
        )
        assert resp.status_code == 409, resp.status_code
        assert manager.get_sbc_by_name("a").custody_ack_required is False
        [row] = _events(manager, "claim_refused")
        assert row["details"]["attempted"] == "POST /sbc/a/edit"

    def test_detail_page_has_the_checkbox(self, env):
        manager, cfg = env
        html = _rest_client(cfg).get("/sbc/a").get_data(as_text=True)
        assert 'name="custody_ack_required_present"' in html
        assert 'name="custody_ack_required"' in html
        assert "checked" not in html.split('name="custody_ack_required"')[1][:40]
        _on(manager)
        html = _rest_client(cfg).get("/sbc/a").get_data(as_text=True)
        assert "checked" in html.split('name="custody_ack_required"')[1][:40]

    def test_detail_page_shows_last_released_not_functional(self, env):
        manager, cfg = env
        client = _rest_client(cfg)
        assert "Last released not functional" not in client.get("/sbc/a").get_data(
            as_text=True
        )
        broken = _break(manager)
        html = client.get("/sbc/a").get_data(as_text=True)
        assert "Last released not functional" in html
        assert "breaker" in html and broken.custody_id in html
        assert STATE in html
        assert "no acknowledgement required" in html
        _on(manager)
        html = client.get("/sbc/a").get_data(as_text=True)
        assert "requires an acknowledgement" in html
        # A claim that ended without a statement doesn't clear it.
        manager.claim_sbc(
            "a",
            "x",
            "mcp-stdio:x",
            "mcp-stdio",
            600,
            "r",
            acknowledge_nonfunctional=True,
        )
        manager.force_release_claim("a", "op")
        assert "Last released not functional" in client.get("/sbc/a").get_data(
            as_text=True
        )
        # A later "yes" does.
        _break(manager, functional="yes")
        assert "Last released not functional" not in client.get("/sbc/a").get_data(
            as_text=True
        )

    def test_detail_page_escapes_state(self, env):
        manager, cfg = env
        manager.claim_sbc("a", "x", "mcp-stdio:x", "mcp-stdio", 600, "r")
        manager.release_claim(
            "a",
            "mcp-stdio:x",
            statement=ReleaseStatement(functional="no", functional_state="<b>x</b>"),
        )
        html = _rest_client(cfg).get("/sbc/a").get_data(as_text=True)
        assert "&lt;b&gt;x&lt;/b&gt;" in html

    def test_detail_page_survives_lookup_failure(self, env):
        manager, cfg = env
        _break(manager)
        with patch.object(
            ResourceManager,
            "last_nonfunctional_release",
            side_effect=RuntimeError("io"),
        ):
            resp = _rest_client(cfg).get("/sbc/a")
        assert resp.status_code == 200
        assert "Last released not functional" not in resp.get_data(as_text=True)
