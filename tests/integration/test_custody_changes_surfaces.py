"""Change declarations (#86, spec #84 §4) on every surface: MCP
record_change, ``labctl record-change`` and ``POST /api/claims/<sbc>/changes``
all go through ResourceManager.record_change, refuse the same way, and the
declared changes reach the next holder's custody on MCP, CLI and REST."""

import json
from unittest.mock import patch

import pytest

from labctl.core import audit
from labctl.core.config import load_config
from labctl.core.manager import get_manager
from labctl.core.models import CHANGES_MAX_PER_CLAIM, ChangeCategory, cli_session_id
from tests.integration.test_custody_surfaces import (
    _call_mcp,
    _expire,
    _rest_client,
    _run_cli,
    _write_config,
)
from tests.integration.test_web_claim_enforcement import BOT, OP, _make

pytest.importorskip("mcp")

CATEGORIES = [c.value for c in ChangeCategory]
OTHER = "mcp-stdio:someone-else"


@pytest.fixture
def env(tmp_path):
    """Boards a, b and c (as Phase 1's surface tests have them)."""
    db, cfg = _write_config(tmp_path)
    manager = get_manager(db)
    for name in ("a", "b", "c"):
        manager.create_sbc(name=name)
    return manager, cfg


@pytest.fixture(autouse=True)
def reset_audit_context():
    audit.set_context("internal", "internal")
    yield
    audit.set_context("internal", "internal")


def _hold(manager, sbc="c", session=OTHER, owner=None):
    return manager.claim_sbc(
        sbc_name=sbc,
        agent_name="holder",
        session_id=session,
        session_kind="mcp-stdio",
        duration_seconds=600,
        reason="holding",
        owner=owner,
    )


def _changes(manager):
    return [
        dict(r) for r in manager.db.execute("SELECT * FROM custody_changes ORDER BY id")
    ]


def _refusals(manager):
    rows = manager.db.execute(
        "SELECT * FROM audit_log WHERE action = 'claim_refused' ORDER BY id"
    )
    return [dict(r, details=json.loads(r["details"])) for r in rows]


def _cli_user():
    from labctl import cli

    return cli._cli_user()


# ---------------------------------------------------------------------------
# MCP
# ---------------------------------------------------------------------------


class TestMcp:
    def test_records_on_your_claim(self, env):
        manager, cfg = env
        _call_mcp(manager, cfg, "claim_sbc", sbc_name="c", duration_minutes=5)
        r = _call_mcp(
            manager,
            cfg,
            "record_change",
            sbc_name="c",
            category="software",
            description=" installed ollama ",
            revert_hint="apt remove ollama",
        )
        assert r["status"] == "recorded" and r["sbc_name"] == "c"
        change = r["change"]
        assert change["claim_id"] == manager.get_active_claim("c").id
        assert (change["category"], change["description"], change["revert_hint"]) == (
            "software",
            "installed ollama",
            "apt remove ollama",
        )
        assert change["actor"] == "mcp-stdio:surfaces"
        assert change["recorded_at"].endswith("Z")
        (event,) = manager.db.execute(
            "SELECT actor, agent, details FROM audit_log WHERE action='record_change'"
        )
        assert (event["actor"], event["agent"]) == (
            "mcp-stdio:surfaces",
            "surfaces-agent",
        )
        assert json.loads(event["details"])["change"] == change["id"]

    def test_revert_hint_optional(self, env):
        manager, cfg = env
        _call_mcp(manager, cfg, "claim_sbc", sbc_name="c", duration_minutes=5)
        r = _call_mcp(
            manager,
            cfg,
            "record_change",
            sbc_name="c",
            category="boot",
            description="BootOrder 0001",
        )
        assert r["change"]["revert_hint"] is None

    @pytest.mark.parametrize("category", ["kernel", "Software", "", " boot"])
    def test_invalid_category_lists_the_valid_ones(self, env, category):
        manager, cfg = env
        _call_mcp(manager, cfg, "claim_sbc", sbc_name="c", duration_minutes=5)
        r = _call_mcp(
            manager,
            cfg,
            "record_change",
            sbc_name="c",
            category=category,
            description="x",
        )
        assert r["error"] == "invalid_category" and r["field"] == "category"
        assert r["valid_categories"] == CATEGORIES
        assert "Nothing was recorded" in r["message"]
        assert _changes(manager) == []

    @pytest.mark.parametrize(
        "kw,field",
        [
            ({"description": "  "}, "description"),
            ({"description": "é" * 513}, "description"),
            ({"description": "x", "revert_hint": "x" * 1025}, "revert_hint"),
        ],
    )
    def test_invalid_change(self, env, kw, field):
        manager, cfg = env
        _call_mcp(manager, cfg, "claim_sbc", sbc_name="c", duration_minutes=5)
        r = _call_mcp(
            manager, cfg, "record_change", sbc_name="c", category="other", **kw
        )
        assert r["error"] == "invalid_change" and r["field"] == field
        assert _changes(manager) == []

    def test_invalid_input_before_the_claim(self, env):
        """Unclaimed or unknown board: a bad category is still reported as
        such, before any lookup."""
        manager, cfg = env
        for sbc in ("c", "nope"):
            r = _call_mcp(
                manager,
                cfg,
                "record_change",
                sbc_name=sbc,
                category="kernel",
                description="x",
            )
            assert r["error"] == "invalid_category"

    def test_unknown_board(self, env):
        manager, cfg = env
        r = _call_mcp(
            manager,
            cfg,
            "record_change",
            sbc_name="nope",
            category="other",
            description="x",
        )
        assert r["error"] == "unknown_sbc"

    def test_no_claim(self, env):
        manager, cfg = env
        r = _call_mcp(
            manager,
            cfg,
            "record_change",
            sbc_name="c",
            category="other",
            description="x",
        )
        assert r["error"] == "claim_not_found"
        assert "claim_sbc" in r["message"]
        assert _refusals(manager) == []  # as release_sbc: not a claim refusal

    def test_expired_claim(self, env):
        manager, cfg = env
        _call_mcp(manager, cfg, "claim_sbc", sbc_name="c", duration_minutes=5)
        _expire(manager, "c")
        r = _call_mcp(
            manager,
            cfg,
            "record_change",
            sbc_name="c",
            category="other",
            description="x",
        )
        assert r["error"] == "claim_not_found"
        assert _changes(manager) == []

    def test_not_claimant_is_recorded(self, env):
        manager, cfg = env
        claim = _hold(manager)
        r = _call_mcp(
            manager,
            cfg,
            "record_change",
            sbc_name="c",
            category="other",
            description="x",
        )
        assert r["error"] == "not_claimant"
        assert r["message"] == "You don't hold the claim on 'c'"
        (event,) = _refusals(manager)
        assert event["details"] == {
            "reason": "not_claimant",
            "attempted": "record_change",
            "holder": "holder",
            "claim": claim.id,
        }
        assert _changes(manager) == []

    def test_too_many_changes(self, env):
        manager, cfg = env
        _call_mcp(manager, cfg, "claim_sbc", sbc_name="c", duration_minutes=5)
        for i in range(CHANGES_MAX_PER_CLAIM):
            _call_mcp(
                manager,
                cfg,
                "record_change",
                sbc_name="c",
                category="other",
                description=f"c{i}",
            )
        r = _call_mcp(
            manager,
            cfg,
            "record_change",
            sbc_name="c",
            category="other",
            description="more",
        )
        assert r["error"] == "too_many_changes"
        assert r["limit"] == CHANGES_MAX_PER_CLAIM
        assert len(_changes(manager)) == CHANGES_MAX_PER_CLAIM

    def test_claim_status_block(self, env):
        """A result about a board you claimed carries your claim status
        (the second content block), as other tools about it do."""
        from labctl import mcp_server

        manager, cfg = env
        _call_mcp(manager, cfg, "claim_sbc", sbc_name="c", duration_minutes=5)
        tool = mcp_server._with_claim_notices(mcp_server.record_change)
        with (
            patch.object(mcp_server, "_get_manager", return_value=manager),
            patch.object(mcp_server, "_get_config", return_value=load_config(cfg)),
            patch.object(mcp_server, "_SESSION_ID", "mcp-stdio:surfaces"),
            patch.object(mcp_server, "_SESSION_KIND", "mcp-stdio"),
        ):
            result = tool(sbc_name="c", category="other", description="x")
        notices = json.loads(result.content[1].text)
        assert "c" in notices["claim_status"]

    def test_tool_schema_and_annotations(self):
        import anyio

        from labctl.mcp_server import _TOOL_ANNOTATION_TABLE, mcp

        tools = {t.name: t for t in anyio.run(mcp.list_tools)}
        tool = tools["record_change"]
        assert set(tool.input_schema["properties"]) == {
            "sbc_name",
            "category",
            "description",
            "revert_hint",
        }
        assert tool.input_schema["required"] == [
            "sbc_name",
            "category",
            "description",
        ]
        assert _TOOL_ANNOTATION_TABLE["record_change"][1:] == (
            False,  # read-only
            False,  # destructive
            False,  # idempotent: each call appends one
            False,  # open world
        )
        for category in CATEGORIES:
            assert f'"{category}"' in tool.description


class TestMcpHttpSameUser:
    """D013: over authenticated HTTP the user's claim is theirs from any
    session: a second MCP connection, a later server process, REST."""

    def _http(self, manager, config, user, session="mcp-http:77-1700000000"):
        from labctl import mcp_server

        return (
            patch.object(mcp_server, "_get_manager", return_value=manager),
            patch.object(mcp_server, "_get_config", return_value=config),
            patch.object(mcp_server, "_SESSION_ID", session),
            patch.object(mcp_server, "_SESSION_KIND", "mcp-http"),
            patch.object(mcp_server, "_authenticated_user", return_value=user),
        )

    def _call(self, manager, config, user, tool, session=None, **kw):
        from labctl import mcp_server

        extra = {} if session is None else {"session": session}
        p = self._http(manager, config, user, **extra)
        with p[0], p[1], p[2], p[3], p[4]:
            return json.loads(getattr(mcp_server, tool)(**kw))

    def test_second_connection_records_on_the_users_claim(self, tmp_path):
        from tests.unit.test_mcp_server import _FakeContext

        app, client, manager = _make(tmp_path)
        manager.create_sbc(name="d")
        config = app.config["LABCTL_CONFIG"]
        first = _FakeContext({"mcp-session-id": "connection-one"})
        claimed = self._call(
            manager,
            config,
            "alice",
            "claim_sbc",
            sbc_name="d",
            reason="r",
            hold="session",
            ctx=first,
        )
        assert claimed["status"] == "claimed"
        # The second connection: same user, its own transport session (it
        # has another custody identity, but the claim is the user's).
        r = self._call(
            manager,
            config,
            "alice",
            "record_change",
            sbc_name="d",
            category="software",
            description="from connection two",
        )
        assert r["status"] == "recorded"
        assert r["change"]["claim_id"] == manager.get_active_claim("d").id

    def test_users_rest_claim_from_mcp(self, tmp_path):
        app, client, manager = _make(tmp_path)
        manager.create_sbc(name="d")
        resp = client.post("/api/claims/d", json={"reason": "r"}, headers=OP)
        assert resp.status_code == 201
        claim_id = manager.get_active_claim("d").id
        config = app.config["LABCTL_CONFIG"]
        r = self._call(
            manager,
            config,
            "alice",
            "record_change",
            session="mcp-http:9-9",
            sbc_name="d",
            category="config",
            description="static IP",
        )
        assert r["status"] == "recorded" and r["change"]["claim_id"] == claim_id
        bob = self._call(
            manager,
            config,
            "bob",
            "record_change",
            sbc_name="d",
            category="config",
            description="mine",
        )
        assert bob["error"] == "not_claimant"
        assert len(_changes(manager)) == 1


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


class TestCli:
    def test_records_on_your_claim(self, env):
        manager, cfg = env
        assert _run_cli(cfg, "claim", "c", "-r", "x").exit_code == 0
        res = _run_cli(
            cfg,
            "record-change",
            "c",
            "--category",
            "storage",
            "wrote sd.img",
            "--revert-hint",
            "flash stock.img",
        )
        assert res.exit_code == 0, res.output
        (row,) = _changes(manager)
        assert res.output.strip() == f"Recorded storage change on 'c' (#{row['id']})"
        assert (row["category"], row["description"], row["revert_hint"]) == (
            "storage",
            "wrote sd.img",
            "flash stock.img",
        )
        claim = manager.get_active_claim("c")
        assert row["claim_id"] == claim.id
        assert claim.session_id == cli_session_id(_cli_user())

    def test_json(self, env):
        manager, cfg = env
        _run_cli(cfg, "claim", "c", "-r", "x")
        res = _run_cli(cfg, "record-change", "c", "--category", "boot", "x", "--json")
        assert res.exit_code == 0, res.output
        out = json.loads(res.output)
        (row,) = _changes(manager)
        assert out["sbc_name"] == "c" and out["id"] == row["id"]
        assert out["category"] == "boot" and out["revert_hint"] is None

    def test_unknown_category_lists_the_valid_ones(self, env):
        manager, cfg = env
        _run_cli(cfg, "claim", "c", "-r", "x")
        res = _run_cli(cfg, "record-change", "c", "--category", "kernel", "x")
        assert res.exit_code == 2
        for category in CATEGORIES:
            assert category in res.output
        assert _changes(manager) == []

    def test_category_required(self, env):
        _, cfg = env
        res = _run_cli(cfg, "record-change", "c", "x")
        assert res.exit_code == 2 and "--category" in res.output
        assert "category is required" in res.output
        for category in CATEGORIES:
            assert category in res.output

    @pytest.mark.parametrize(
        "args,hint",
        [
            (["  "], "DESCRIPTION"),
            (["é" * 513], "DESCRIPTION"),
            (["x", "--revert-hint", "x" * 1025], "--revert-hint"),
        ],
    )
    def test_invalid_change(self, env, args, hint):
        manager, cfg = env
        _run_cli(cfg, "claim", "c", "-r", "x")
        res = _run_cli(cfg, "record-change", "c", "--category", "other", *args)
        assert res.exit_code == 2, res.output
        assert hint in res.output and "Nothing was recorded" in res.output
        assert _changes(manager) == []

    def test_unknown_board(self, env):
        _, cfg = env
        res = _run_cli(cfg, "record-change", "nope", "--category", "other", "x")
        assert res.exit_code == 1 and "does not exist" in res.output

    def test_no_claim(self, env):
        manager, cfg = env
        res = _run_cli(cfg, "record-change", "c", "--category", "other", "x")
        assert res.exit_code == 1
        assert "No active claim" in res.output and "labctl claim c" in res.output
        assert _refusals(manager) == []

    def test_not_claimant_is_recorded(self, env):
        manager, cfg = env
        _hold(manager)
        res = _run_cli(cfg, "record-change", "c", "--category", "other", "x")
        assert res.exit_code == 1
        assert "different session" in res.output
        (event,) = _refusals(manager)
        assert event["details"]["reason"] == "not_claimant"
        assert event["details"]["attempted"] == "labctl record-change"
        assert _changes(manager) == []

    def test_too_many_changes(self, env):
        manager, cfg = env
        _run_cli(cfg, "claim", "c", "-r", "x")
        session = cli_session_id(_cli_user())
        for i in range(CHANGES_MAX_PER_CLAIM):
            manager.record_change("c", session, "other", f"c{i}")
        res = _run_cli(cfg, "record-change", "c", "--category", "other", "x")
        assert res.exit_code == 1 and "100 declared changes" in res.output
        assert "describe the rest in 'labctl release --summary'" in res.output
        assert "release_sbc" not in res.output


# ---------------------------------------------------------------------------
# REST
# ---------------------------------------------------------------------------


class TestRest:
    @pytest.fixture
    def rest(self, tmp_path):
        _, client, manager = _make(tmp_path)
        manager.create_sbc(name="d")
        return client, manager

    def _claim(self, client, headers=OP):
        resp = client.post("/api/claims/d", json={"reason": "r"}, headers=headers)
        assert resp.status_code == 201
        return resp.get_json()["claim"]

    def test_records_on_your_claim(self, rest):
        client, manager = rest
        self._claim(client)
        resp = client.post(
            "/api/claims/d/changes",
            json={
                "category": "firmware",
                "description": "fw 2.1",
                "revert_hint": "fw 2.0",
            },
            headers=OP,
        )
        assert resp.status_code == 201
        body = resp.get_json()
        assert body["status"] == "recorded" and body["sbc_name"] == "d"
        change = body["change"]
        assert change["claim_id"] == manager.get_active_claim("d").id
        assert change["actor"] == "api:alice"
        assert (change["category"], change["description"], change["revert_hint"]) == (
            "firmware",
            "fw 2.1",
            "fw 2.0",
        )

    def test_json_whatever_the_content_type(self, rest):
        """D016 decision 10: curl -d sends JSON as a form."""
        client, manager = rest
        self._claim(client)
        resp = client.post(
            "/api/claims/d/changes",
            data=json.dumps({"category": "other", "description": "x"}),
            content_type="application/x-www-form-urlencoded",
            headers=OP,
        )
        assert resp.status_code == 201

    @pytest.mark.parametrize(
        "kwargs",
        [
            {
                "data": "category=other&description=x",
                "content_type": "application/x-www-form-urlencoded",
            },
            {"data": {"description": "x"}, "content_type": "multipart/form-data"},
            {
                "data": "revert_hint=",
                "content_type": "application/x-www-form-urlencoded",
            },
            {"json": ["category", "other"]},
            {"json": "other"},
            {"data": "not json", "content_type": "text/plain"},
        ],
    )
    def test_refused_bodies(self, rest, kwargs):
        client, manager = rest
        self._claim(client)
        resp = client.post("/api/claims/d/changes", headers=OP, **kwargs)
        assert resp.status_code == 400
        body = resp.get_json()
        assert (body["error"], body["field"]) == ("invalid_change", "body")
        assert "Nothing was recorded" in body["message"]
        assert _changes(manager) == []

    def test_form_without_change_fields_reads_as_empty(self, rest):
        """A form not carrying a change field is not read: no category."""
        client, _ = rest
        self._claim(client)
        resp = client.post(
            "/api/claims/d/changes",
            data="other=1",
            content_type="application/x-www-form-urlencoded",
            headers=OP,
        )
        assert resp.status_code == 400
        assert resp.get_json()["error"] == "invalid_category"

    @pytest.mark.parametrize("category", ["kernel", 5, None, ["boot"], "BOOT"])
    def test_invalid_category(self, rest, category):
        client, manager = rest
        self._claim(client)
        resp = client.post(
            "/api/claims/d/changes",
            json={"category": category, "description": "x"},
            headers=OP,
        )
        assert resp.status_code == 400
        body = resp.get_json()
        assert body["error"] == "invalid_category" and body["field"] == "category"
        assert body["valid_categories"] == CATEGORIES
        assert _changes(manager) == []

    @pytest.mark.parametrize(
        "extra,field",
        [
            ({}, "description"),
            ({"description": 5}, "description"),
            ({"description": ""}, "description"),
            ({"description": "x", "revert_hint": ["a"]}, "revert_hint"),
            ({"description": "x", "revert_hint": "x" * 1025}, "revert_hint"),
        ],
    )
    def test_invalid_change(self, rest, extra, field):
        client, manager = rest
        self._claim(client)
        resp = client.post(
            "/api/claims/d/changes", json={"category": "other", **extra}, headers=OP
        )
        assert resp.status_code == 400
        body = resp.get_json()
        assert body["error"] == "invalid_change" and body["field"] == field
        assert "valid_categories" not in body

    def test_unknown_board(self, rest):
        client, _ = rest
        resp = client.post(
            "/api/claims/nope/changes",
            json={"category": "other", "description": "x"},
            headers=OP,
        )
        assert resp.status_code == 404

    def test_no_claim(self, rest):
        client, manager = rest
        resp = client.post(
            "/api/claims/d/changes",
            json={"category": "other", "description": "x"},
            headers=OP,
        )
        assert resp.status_code == 404
        assert resp.get_json()["error"] == "claim_not_found"
        assert _refusals(manager) == []

    def test_not_claimant_is_recorded(self, rest):
        client, manager = rest
        self._claim(client, headers=BOT)
        resp = client.post(
            "/api/claims/d/changes",
            json={"category": "other", "description": "x"},
            headers=OP,  # an operator, but only the holder declares
        )
        assert resp.status_code == 403
        assert resp.get_json()["error"] == "not_claimant"
        (event,) = _refusals(manager)
        assert event["details"]["reason"] == "not_claimant"
        assert event["details"]["attempted"] == "POST /api/claims/d/changes"
        assert _changes(manager) == []

    def test_users_mcp_claim_from_rest(self, rest):
        """D013 the other way: alice's MCP HTTP claim, declared on over
        REST by alice."""
        client, manager = rest
        claim = _hold(manager, sbc="d", session="mcp-http:1-1:alice", owner="alice")
        resp = client.post(
            "/api/claims/d/changes",
            json={"category": "other", "description": "x"},
            headers=OP,
        )
        assert resp.status_code == 201
        assert resp.get_json()["change"]["claim_id"] == claim.id

    def test_too_many_changes(self, rest):
        client, manager = rest
        self._claim(client)
        for i in range(CHANGES_MAX_PER_CLAIM):
            manager.record_change("d", "web:alice", "other", f"c{i}", owner="alice")
        resp = client.post(
            "/api/claims/d/changes",
            json={"category": "other", "description": "x"},
            headers=OP,
        )
        assert resp.status_code == 409
        body = resp.get_json()
        assert body["error"] == "too_many_changes"
        assert body["limit"] == CHANGES_MAX_PER_CLAIM
        assert body["message"].endswith(
            "describe the rest in the summary field of POST /api/claims/d/release"
        )
        assert "release_sbc" not in body["message"]


# ---------------------------------------------------------------------------
# The next holder sees them, on every surface
# ---------------------------------------------------------------------------


def _a_declares_and_releases(manager, cfg):
    """MCP agent A claims c as task-a, declares two changes, releases."""
    a = "mcp-stdio:agent-a"
    _call_mcp(
        manager,
        cfg,
        "claim_sbc",
        session=a,
        sbc_name="c",
        duration_minutes=5,
        custody_id="task-a",
    )
    _call_mcp(
        manager,
        cfg,
        "record_change",
        session=a,
        sbc_name="c",
        category="software",
        description="installed ollama",
        revert_hint="apt remove ollama",
    )
    _call_mcp(
        manager,
        cfg,
        "record_change",
        session=a,
        sbc_name="c",
        category="boot",
        description="BootOrder 0001",
    )
    _call_mcp(
        manager,
        cfg,
        "release_sbc",
        session=a,
        sbc_name="c",
        summary="ollama installed",
        functional="yes",
    )


class TestNextHolder:
    def test_mcp_claim_and_get_custody(self, env):
        manager, cfg = env
        _a_declares_and_releases(manager, cfg)
        b = "mcp-stdio:agent-b"
        claimed = _call_mcp(
            manager,
            cfg,
            "claim_sbc",
            session=b,
            sbc_name="c",
            duration_minutes=5,
            custody_id="task-b",
        )
        (holder,) = claimed["custody"]["holders_since"]
        assert holder["custody_id"] == "task-a"
        assert holder["changes"] == [
            {
                "category": "software",
                "description": "installed ollama",
                "revert_hint": "apt remove ollama",
            },
            {"category": "boot", "description": "BootOrder 0001"},
        ]
        full = _call_mcp(manager, cfg, "get_custody", session=b, sbc_name="c")
        (holder,) = full["holders_since"]
        assert [
            (c["category"], c["description"], c["revert_hint"])
            for c in holder["changes"]
        ] == [
            ("software", "installed ollama", "apt remove ollama"),
            ("boot", "BootOrder 0001", None),
        ]
        assert all(c["recorded_at"] for c in holder["changes"])

    def test_three_surfaces_agree(self, env):
        """get_custody, ``labctl custody --json`` and the REST custody
        route show the same changes (one core function)."""
        manager, cfg = env
        _a_declares_and_releases(manager, cfg)
        via_mcp = _call_mcp(
            manager, cfg, "get_custody", sbc_name="c", custody_id="task-b"
        )
        res = _run_cli(cfg, "custody", "c", "--custody-id", "task-b", "--json")
        assert res.exit_code == 0, res.output
        via_rest = _rest_client(cfg).get(
            "/api/claims/c/custody", query_string={"custody_id": "task-b"}
        )
        assert via_mcp == json.loads(res.output) == via_rest.get_json()
        assert len(via_mcp["holders_since"][0]["changes"]) == 2

    def test_cli_custody_text(self, env):
        manager, cfg = env
        _a_declares_and_releases(manager, cfg)
        res = _run_cli(cfg, "custody", "c", "--custody-id", "task-b")
        assert res.exit_code == 0, res.output
        assert "declared [software] at " in res.output
        assert ": installed ollama" in res.output
        assert "        revert: apt remove ollama" in res.output
        assert "declared [boot] at " in res.output

    def test_cli_claim_notice(self, env):
        manager, cfg = env
        _a_declares_and_releases(manager, cfg)
        res = _run_cli(cfg, "claim", "c", "-r", "x")
        assert res.exit_code == 0, res.output
        assert (
            "    declared [software] installed ollama (revert: apt remove ollama)"
            in res.output
        )
        assert "    declared [boot] BootOrder 0001" in res.output

    def test_cli_claim_notice_counts(self, env):
        """When the texts don't fit the compact block, the notice gives
        their count and points at 'labctl custody'."""
        manager, cfg = env
        a = "mcp-stdio:agent-a"
        _call_mcp(
            manager, cfg, "claim_sbc", session=a, sbc_name="c", duration_minutes=5
        )
        for i in range(30):
            _call_mcp(
                manager,
                cfg,
                "record_change",
                session=a,
                sbc_name="c",
                category="other",
                description=f"{i} " + "x" * 200,
            )
        _call_mcp(manager, cfg, "release_sbc", session=a, sbc_name="c")
        res = _run_cli(cfg, "claim", "c", "-r", "x")
        assert res.exit_code == 0, res.output
        assert "    declared 30 change(s): see 'labctl custody'" in res.output

    def test_rest_claim_response(self, env):
        manager, cfg = env
        _a_declares_and_releases(manager, cfg)
        resp = _rest_client(cfg).post("/api/claims/c", json={"reason": "r"})
        assert resp.status_code == 201
        (holder,) = resp.get_json()["custody"]["holders_since"]
        assert [c["category"] for c in holder["changes"]] == ["software", "boot"]

    def test_unchanged_cli_notice_without_changes(self, env):
        """No holder declared anything: the notice is as before #86."""
        manager, cfg = env
        _hold(manager)
        manager.release_claim("c", OTHER)
        res = _run_cli(cfg, "claim", "c", "-r", "x")
        assert res.exit_code == 0, res.output
        assert "declared" not in res.output


# ---------------------------------------------------------------------------
# Agent guidance (#84 §6)
# ---------------------------------------------------------------------------


class TestGuidance:
    def test_server_instructions(self):
        from labctl.mcp_server import mcp

        text = mcp.instructions
        for phrase in (
            "you may modify a board as the task needs",
            "leave it functional",
            "record each change with record_change",
            "pass summary, functional_state, functional and a fingerprint to "
            "release_sbc",
            "Pass the same custody_id to claim_sbc across the sessions of one task",
            "changes over SSH or at the bench are not recorded",
            "compare the last fingerprint",
            "nonfunctional_unacknowledged",
            "acknowledge_nonfunctional=true",
        ):
            assert phrase in text, phrase

    def test_tool_descriptions(self):
        import anyio

        from labctl.mcp_server import mcp

        tools = {t.name: t.description for t in anyio.run(mcp.list_tools)}
        assert "record_change" in tools["claim_sbc"]
        assert "custody_id" in tools["claim_sbc"]
        assert "record_change" in tools["release_sbc"]
        assert "record_change" in tools["get_custody"]
        assert "claim_sbc" in tools["record_change"]

    def test_skill_step_1b(self):
        from labctl import claude_skills

        text = claude_skills.text("deploy-and-test").decode()
        step = text.split("## Step 1b", 1)[1].split("\n## ", 1)[0]
        for phrase in (
            "custody_id=<task id>",
            "same custody_id across the sessions of one task",
            "record_change(sbc_name=<sbc>, category=",
            "provided you leave it functional",
            "Custody reports only recorded activity",
            "Compare the last fingerprint with the board",
            "nonfunctional_unacknowledged",
            "acknowledge_nonfunctional=true",
            "`summary`",
            "`functional_state`",
            "`functional`",
            "`fingerprint`",
        ):
            assert phrase in step, phrase


class TestErrorMessagesOnSurfaces:
    """A huge bad category is quoted short; a missing category or
    description says it is required on REST (#86 review). Over MCP the
    SDK refuses those (TestThroughTheSdk)."""

    HUGE = "k" * 1_000_000

    def test_mcp_huge_category(self, env):
        manager, cfg = env
        r = _call_mcp(
            manager,
            cfg,
            "record_change",
            sbc_name="c",
            category=self.HUGE,
            description="x",
        )
        assert r["error"] == "invalid_category"
        assert len(r["message"]) < 300 and "…" in r["message"]
        assert r["valid_categories"] == CATEGORIES

    def test_rest_huge_category(self, tmp_path):
        _, client, manager = _make(tmp_path)
        manager.create_sbc(name="d")
        resp = client.post(
            "/api/claims/d/changes",
            json={"category": self.HUGE, "description": "x"},
            headers=OP,
        )
        assert resp.status_code == 400
        assert len(resp.data) < 1000
        body = resp.get_json()
        assert body["error"] == "invalid_category" and "…" in body["message"]

    @pytest.mark.parametrize(
        "kwargs",
        [
            {},  # no body at all
            {"json": {}},
            {"data": "other=1", "content_type": "application/x-www-form-urlencoded"},
        ],
    )
    def test_rest_missing_category(self, tmp_path, kwargs):
        _, client, manager = _make(tmp_path)
        manager.create_sbc(name="d")
        resp = client.post("/api/claims/d/changes", headers=OP, **kwargs)
        assert resp.status_code == 400
        body = resp.get_json()
        assert body["error"] == "invalid_category" and body["field"] == "category"
        assert body["message"].startswith("category is required: one of software")
        assert "None" not in body["message"]
        assert body["valid_categories"] == CATEGORIES

    def test_rest_missing_description(self, tmp_path):
        _, client, manager = _make(tmp_path)
        manager.create_sbc(name="d")
        resp = client.post(
            "/api/claims/d/changes", json={"category": "other"}, headers=OP
        )
        assert resp.status_code == 400
        body = resp.get_json()
        assert (body["error"], body["field"]) == ("invalid_change", "description")
        assert body["message"].startswith("description is required")


class TestReviewRound2:
    """A huge --category on the CLI, lone surrogates on every surface, and
    the too_many_changes message (#86 review 2)."""

    def test_cli_huge_category_quoted_short(self, env):
        manager, cfg = env
        _run_cli(cfg, "claim", "c", "-r", "x")
        res = _run_cli(cfg, "record-change", "c", "--category", "k" * 100_000, "x")
        assert res.exit_code == 2
        assert len(res.output) < 5000
        assert "--category" in res.output and "…" in res.output
        for category in CATEGORIES:
            assert category in res.output
        assert _changes(manager) == []

    def test_cli_help_lists_the_categories(self, env):
        _, cfg = env
        res = _run_cli(cfg, "record-change", "--help")
        assert res.exit_code == 0
        for category in CATEGORIES:
            assert category in res.output

    @pytest.mark.parametrize(
        "kw,field",
        [
            ({"description": "x\ud800"}, "description"),
            ({"description": "x", "revert_hint": "\udcff undo"}, "revert_hint"),
        ],
    )
    def test_mcp_lone_surrogate(self, env, kw, field):
        manager, cfg = env
        _call_mcp(manager, cfg, "claim_sbc", sbc_name="c", duration_minutes=5)
        r = _call_mcp(
            manager, cfg, "record_change", sbc_name="c", category="other", **kw
        )
        assert (r["error"], r["field"]) == ("invalid_change", field)
        assert "surrogate" in r["message"]
        assert _changes(manager) == []

    @pytest.mark.parametrize(
        "body,field",
        [
            ('{"category": "other", "description": "x\\ud800"}', "description"),
            (
                '{"category": "other", "description": "x", "revert_hint": "\\udfff"}',
                "revert_hint",
            ),
        ],
    )
    def test_rest_lone_surrogate(self, tmp_path, body, field):
        _, client, manager = _make(tmp_path)
        manager.create_sbc(name="d")
        client.post("/api/claims/d", json={"reason": "r"}, headers=OP)
        resp = client.post(
            "/api/claims/d/changes",
            data=body,
            content_type="application/json",
            headers=OP,
        )
        assert resp.status_code == 400
        body = resp.get_json()
        assert (body["error"], body["field"]) == ("invalid_change", field)
        assert _changes(manager) == []

    @pytest.mark.parametrize(
        "args,hint",
        [
            (["x\udc80"], "DESCRIPTION"),
            (["x", "--revert-hint", "\udc80"], "--revert-hint"),
        ],
    )
    def test_cli_lone_surrogate(self, env, args, hint):
        """argv decoded with surrogateescape carries lone surrogates."""
        manager, cfg = env
        _run_cli(cfg, "claim", "c", "-r", "x")
        res = _run_cli(cfg, "record-change", "c", "--category", "other", *args)
        assert res.exit_code == 2, res.output
        assert hint in res.output and "surrogate" in res.output
        assert res.exception is None or isinstance(res.exception, SystemExit)
        assert _changes(manager) == []

    def test_rest_release_statement_lone_surrogate(self, tmp_path):
        _, client, manager = _make(tmp_path)
        manager.create_sbc(name="d")
        client.post("/api/claims/d", json={"reason": "r"}, headers=OP)
        for body, field in (
            ('{"summary": "ok \\ud800"}', "summary"),
            ('{"functional_state": "\\udc00"}', "functional_state"),
            ('{"fingerprint": {"k": "v\\ud800"}}', "fingerprint"),
            ('{"fingerprint": {"\\ud800": "v"}}', "fingerprint"),
        ):
            resp = client.post(
                "/api/claims/d/release",
                data=body,
                content_type="application/json",
                headers=OP,
            )
            assert resp.status_code == 400, body
            out = resp.get_json()
            assert (out["error"], out["field"]) == ("invalid_release_statement", field)
            assert manager.get_active_claim("d") is not None  # nothing released

    def test_mcp_too_many_message(self, env):
        manager, cfg = env
        _call_mcp(manager, cfg, "claim_sbc", sbc_name="c", duration_minutes=5)
        claim = manager.get_active_claim("c")
        for i in range(CHANGES_MAX_PER_CLAIM):
            manager.record_change("c", claim.session_id, "other", f"c{i}")
        r = _call_mcp(
            manager,
            cfg,
            "record_change",
            sbc_name="c",
            category="other",
            description="more",
        )
        assert r["error"] == "too_many_changes"
        assert r["message"].endswith(
            "describe the rest in release_sbc's summary. Nothing was recorded."
        )


class TestGuidanceRound2:
    def test_skill_error_handling(self):
        from labctl import claude_skills

        text = claude_skills.text("deploy-and-test").decode()
        errors = text.split("## Error Handling", 1)[1]
        assert "with the release statement Step 1b describes" in errors
        assert "nonfunctional_unacknowledged" in errors
        assert "acknowledge_nonfunctional=true" in errors

    def test_agents_doc_snippet(self):
        from pathlib import Path

        doc = Path(__file__).resolve().parents[2] / "docs" / "CLAUDE_CODE_AGENTS.md"
        section = doc.read_text().split("## Agent instructions", 1)[1]
        snippet = section.split("```markdown", 1)[1].split("```", 1)[0]
        for phrase in (
            "custody_id",
            "same `custody_id`",
            "record_change",
            "`summary`",
            "`functional_state`",
            "`functional`",
            "`fingerprint`",
            "compare its\n  last fingerprint",
            "nonfunctional_unacknowledged",
        ):
            assert phrase in snippet, phrase


class TestThroughTheSdk:
    """record_change called as a client calls it, through the MCP SDK's
    argument handling (mcp.call_tool). Its three text arguments are
    exactly ``str``, so the SDK passes strings through as given (it would
    json.loads a string for any other annotation) and refuses a missing,
    null or non-string value itself (#86 review 5, the owner's option
    (a))."""

    def _patched(self, manager, cfg):
        from tests.integration.test_custody_surfaces import _mcp_patches

        return _mcp_patches(manager, cfg)

    def _call(self, manager, cfg, arguments):
        import anyio

        from labctl import mcp_server

        p = self._patched(manager, cfg)
        with p[0], p[1], p[2], p[3], p[4]:
            result = anyio.run(mcp_server.mcp.call_tool, "record_change", arguments)
        assert not result.is_error, result
        return json.loads(result.content[0].text)

    def _refused_by_sdk(self, manager, cfg, arguments):
        import anyio
        from mcp.server.mcpserver.exceptions import ToolError

        from labctl import mcp_server

        p = self._patched(manager, cfg)
        with p[0], p[1], p[2], p[3], p[4]:
            with pytest.raises(ToolError) as exc:
                anyio.run(mcp_server.mcp.call_tool, "record_change", arguments)
        return str(exc.value)

    @pytest.fixture
    def held(self, env):
        manager, cfg = env
        _call_mcp(manager, cfg, "claim_sbc", sbc_name="c", duration_minutes=5)
        return manager, cfg

    def test_annotations_are_exactly_str(self):
        """The SDK pre-parses JSON in any string argument whose annotation
        is not exactly ``str`` (FuncMetadata.pre_parse_json)."""
        from labctl.mcp_server import mcp

        tool = mcp._tool_manager.get_tool("record_change")
        fields = tool.fn_metadata.arg_model.model_fields
        for name in ("sbc_name", "category", "description", "revert_hint"):
            assert fields[name].annotation is str, name

    @pytest.mark.parametrize(
        "arguments,argument",
        [
            ({"description": "x"}, "category"),  # omitted
            ({"category": None, "description": "x"}, "category"),
            ({"category": 5, "description": "x"}, "category"),
            ({"category": ["boot"], "description": "x"}, "category"),
            ({"category": "other"}, "description"),  # omitted
            ({"category": "other", "description": None}, "description"),
            ({"category": "other", "description": 5}, "description"),
            ({"category": "other", "description": {"a": 1}}, "description"),
            (
                {"category": "other", "description": "x", "revert_hint": None},
                "revert_hint",
            ),
            (
                {"category": "other", "description": "x", "revert_hint": 5},
                "revert_hint",
            ),
        ],
    )
    def test_missing_null_or_non_string_refused_by_the_sdk(
        self, held, arguments, argument
    ):
        """The accepted cost of option (a): the SDK's own validation error,
        naming the argument, and nothing recorded."""
        manager, cfg = held
        message = self._refused_by_sdk(manager, cfg, {"sbc_name": "c", **arguments})
        assert "validation error" in message
        assert f"\n{argument}\n" in message
        assert _changes(manager) == []

    @pytest.mark.parametrize(
        "category", ["bogus", "null", "[]", "5", "BOOT", " boot", "", "k" * 10_000]
    )
    def test_wrong_category_string(self, held, category):
        manager, cfg = held
        r = self._call(
            manager, cfg, {"sbc_name": "c", "category": category, "description": "x"}
        )
        assert (r["error"], r["field"]) == ("invalid_category", "category")
        assert r["valid_categories"] == CATEGORIES
        assert len(r["message"]) < 300
        assert _changes(manager) == []

    JSONISH = [
        "null",
        "[]",
        "{}",
        '["/boot/extlinux.conf"]',
        '{"BootOrder": "0001"}',
        '"5"',
        "5",
        "true",
        "1.5",
    ]

    @pytest.mark.parametrize("text", JSONISH)
    def test_json_like_text_recorded_verbatim(self, held, text):
        manager, cfg = held
        r = self._call(
            manager,
            cfg,
            {
                "sbc_name": "c",
                "category": "boot",
                "description": text,
                "revert_hint": text,
            },
        )
        assert r["status"] == "recorded"
        assert (r["change"]["description"], r["change"]["revert_hint"]) == (
            text,
            text,
        )
        (row,) = _changes(manager)
        assert (row["description"], row["revert_hint"]) == (text, text)

    @pytest.mark.parametrize(
        "arguments,field",
        [
            ({"description": "  "}, "description"),
            ({"description": ""}, "description"),
            ({"description": "é" * 513}, "description"),  # 1026 bytes
            ({"description": "x", "revert_hint": "x" * 1025}, "revert_hint"),
            ({"description": "x\ud800"}, "description"),
            ({"description": "x", "revert_hint": "\udcff undo"}, "revert_hint"),
        ],
    )
    def test_bad_text(self, held, arguments, field):
        manager, cfg = held
        r = self._call(
            manager, cfg, {"sbc_name": "c", "category": "other", **arguments}
        )
        assert (r["error"], r["field"]) == ("invalid_change", field)
        assert r["message"].endswith("Nothing was recorded.")
        assert _changes(manager) == []

    def test_limits_are_inclusive(self, held):
        manager, cfg = held
        r = self._call(
            manager,
            cfg,
            {
                "sbc_name": "c",
                "category": "other",
                "description": "é" * 512,
                "revert_hint": "x" * 1024,
            },
        )
        assert r["status"] == "recorded"

    @pytest.mark.parametrize("hint", ["", "   "])
    def test_blank_revert_hint_means_none(self, held, hint):
        manager, cfg = held
        r = self._call(
            manager,
            cfg,
            {
                "sbc_name": "c",
                "category": "other",
                "description": "x",
                "revert_hint": hint,
            },
        )
        assert r["status"] == "recorded" and r["change"]["revert_hint"] is None

    def test_a_valid_call_still_works(self, held):
        manager, cfg = held
        r = self._call(
            manager,
            cfg,
            {
                "sbc_name": "c",
                "category": "boot",
                "description": "BootOrder 0001",
                "revert_hint": "efibootmgr -o 0000",
            },
        )
        assert r["status"] == "recorded"
        (row,) = _changes(manager)
        assert (row["category"], row["revert_hint"]) == ("boot", "efibootmgr -o 0000")
        r = self._call(
            manager, cfg, {"sbc_name": "c", "category": "other", "description": "x"}
        )
        assert r["status"] == "recorded" and r["change"]["revert_hint"] is None

    def test_sbc_name_still_required(self, held):
        manager, cfg = held
        message = self._refused_by_sdk(
            manager, cfg, {"category": "other", "description": "x"}
        )
        assert "sbc_name" in message

    def test_schema(self):
        """The published schema, exactly: category and description
        required, category an enum, revert_hint optional (blank default)."""
        import anyio

        from labctl.mcp_server import mcp

        tool = {t.name: t for t in anyio.run(mcp.list_tools)}["record_change"]
        assert tool.input_schema == {
            "type": "object",
            "title": "record_changeArguments",
            "required": ["sbc_name", "category", "description"],
            "properties": {
                "sbc_name": {"title": "Sbc Name", "type": "string"},
                "category": {
                    "title": "Category",
                    "type": "string",
                    "enum": CATEGORIES,
                    "description": "One of: software, boot, storage, firmware,"
                    " config, hardware, other",
                },
                "description": {
                    "title": "Description",
                    "type": "string",
                    "description": "What you changed (at most 1024 bytes as UTF-8)",
                },
                "revert_hint": {
                    "title": "Revert Hint",
                    "type": "string",
                    "default": "",
                    "description": "How to undo it (optional; blank means none;"
                    " at most 1024 bytes)",
                },
            },
        }

    def test_no_edit_of_the_sdk_tool_manager(self):
        """The schema comes from the signature alone (review 5)."""
        from pathlib import Path

        import labctl.mcp_server as module

        source = Path(module.__file__).read_text()
        assert "_tool_manager" not in source
        assert "_publish_record_change_schema" not in source


class TestMultiLineText:
    """A description or revert hint with newlines is stored as given, and
    the CLI prints its continuation lines indented under their entry
    (#86 review 4)."""

    @pytest.fixture
    def released(self, env):
        manager, cfg = env
        a = "mcp-stdio:agent-a"
        _call_mcp(
            manager, cfg, "claim_sbc", session=a, sbc_name="c", duration_minutes=5
        )
        _call_mcp(
            manager,
            cfg,
            "record_change",
            session=a,
            sbc_name="c",
            category="config",
            description="edited fstab:\n/dev/sda1 /data\r\nnoatime",
            revert_hint="restore\nfstab.bak",
        )
        _call_mcp(
            manager,
            cfg,
            "release_sbc",
            session=a,
            sbc_name="c",
            summary="two\nlines",
            functional_state="boots\nto login",
        )
        return manager, cfg

    def test_stored_as_given(self, released):
        manager, _ = released
        (row,) = _changes(manager)
        assert row["description"] == "edited fstab:\n/dev/sda1 /data\r\nnoatime"
        assert row["revert_hint"] == "restore\nfstab.bak"

    def test_claim_notice(self, released):
        _, cfg = released
        res = _run_cli(cfg, "claim", "c", "-r", "x")
        assert res.exit_code == 0, res.output
        assert (
            "    declared [config] edited fstab:\n"
            "      /dev/sda1 /data\n"
            "      noatime (revert: restore\n"
            "      fstab.bak)\n"
        ) in res.output
        assert "\r" not in res.output

    def test_custody_text(self, released):
        _, cfg = released
        res = _run_cli(cfg, "custody", "c", "--custody-id", "task-b")
        assert res.exit_code == 0, res.output
        lines = res.output.splitlines()
        i = next(n for n, line in enumerate(lines) if "declared [config]" in line)
        assert lines[i].startswith("      declared [config] at ")
        assert lines[i].endswith(": edited fstab:")
        assert lines[i + 1 : i + 5] == [
            "        /dev/sda1 /data",
            "        noatime",
            "        revert: restore",
            "          fstab.bak",
        ]
        # The release statement's lines (Phase 1 printing, same helper).
        assert "      summary: two\n        lines\n" in res.output
        assert "      at power-on: boots\n        to login\n" in res.output

    def test_single_line_unchanged(self, env):
        from labctl.cli import _hanging

        assert _hanging("one line", "    ") == "one line"
        assert _hanging("", "    ") == ""
        assert _hanging("a\nb\n", "  ") == "a\n  b"
        assert _hanging("a\r\nb", "  ") == "a\n  b"
        # A blank continuation line carries no trailing spaces.
        assert _hanging("a\n\nb", "  ") == "a\n\n  b"
        # Only "\n" separates lines, not the other str.splitlines() ones.
        for sep in ("\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85"):
            assert _hanging(f"a{sep}b", "  ") == f"a{sep}b"
        assert _hanging("a\u2028b\u2029c", "  ") == "a\u2028b\u2029c"
