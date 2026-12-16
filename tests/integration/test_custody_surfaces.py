"""Custody (#84 §5): MCP get_custody, ``labctl custody --json`` and
``GET /api/claims/<sbc>/custody`` all show ResourceManager.get_custody.

The same database state, custody id and ``since`` must give the same
output on all three surfaces, including the retention horizon each takes
from ``claims.auto_prune_released_after_days``.
"""

import json
from datetime import timedelta
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from labctl.cli import main
from labctl.core import audit, timeutil
from labctl.core.config import load_config
from labctl.core.manager import get_manager
from labctl.core.models import PlugType, ReleaseStatement
from labctl.web.app import create_app
from tests.integration.test_web_claim_enforcement import BOT, BOT2, OP, _make

pytest.importorskip("mcp")

RETENTION_DAYS = 7


@pytest.fixture
def lab(tmp_path):
    """A board with a history: the caller's (``agent-x``) release, then
    another agent's release with a statement, one force-released claim,
    an action outside any claim, and a claim held now."""
    db = tmp_path / "lab.db"
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        f"database_path: {db}\n"
        "claims:\n"
        f"  auto_prune_released_after_days: {RETENTION_DAYS}\n"
    )
    manager = get_manager(db)
    sbc = manager.create_sbc(name="pi")

    def claim(session, agent, custody_id=None):
        manager.claim_sbc(
            sbc_name="pi",
            agent_name=agent,
            session_id=session,
            session_kind="mcp-stdio",
            duration_seconds=600,
            reason=f"{agent} at work",
            custody_id=custody_id,
        )

    claim("mcp-stdio:x", "x", custody_id="agent-x")
    manager.release_claim("pi", "mcp-stdio:x")
    claim("mcp-stdio:y", "y")
    manager.release_claim(
        "pi",
        "mcp-stdio:y",
        statement=ReleaseStatement(
            summary="new kernel",
            functional="no",
            functional_state="no network",
            fingerprint={"uname -r": "6.7.0"},
        ),
    )
    claim("mcp-stdio:z", "z")
    manager.force_release_claim("pi", "stuck")
    with audit.activity_context("cli:bob", "cli"):
        manager.update_sbc(sbc.id, description="bench 2")
    claim("mcp-stdio:w", "w")
    return manager, config_path


def _mcp(config_path, manager, **args):
    from labctl import mcp_server

    with (
        patch.object(mcp_server, "_get_manager", return_value=manager),
        patch.object(mcp_server, "_get_config", return_value=load_config(config_path)),
    ):
        return json.loads(mcp_server.get_custody("pi", **args))


def _cli(config_path, custody_id, since):
    args = ["-c", str(config_path), "custody", "pi", "--json"]
    args += ["--custody-id", custody_id]
    if since is not None:
        args += ["--since", since]
    result = CliRunner().invoke(main, args)
    assert result.exit_code == 0, result.output
    return json.loads(result.output)


def _rest(config_path, custody_id, since):
    app = create_app(load_config(config_path))
    app.config["TESTING"] = True
    query = {"custody_id": custody_id}
    if since is not None:
        query["since"] = since
    resp = app.test_client().get("/api/claims/pi/custody", query_string=query)
    assert resp.status_code == 200, resp.data
    return resp.get_json()


@pytest.mark.parametrize("since_days", [None, 1, RETENTION_DAYS + 1])
def test_three_surfaces_agree(lab, since_days):
    manager, config_path = lab
    since = (
        None
        if since_days is None
        else timeutil.iso(timeutil.now() - timedelta(days=since_days))
    )
    via_mcp = _mcp(config_path, manager, custody_id="agent-x", since=since)
    via_cli = _cli(config_path, "agent-x", since)
    via_rest = _rest(config_path, "agent-x", since)
    assert via_mcp == via_cli == via_rest

    # It is the full block of the one core function, plus sbc_name.
    expected = manager.get_custody(
        "pi", "agent-x", since=since, full=True, retention_days=RETENTION_DAYS
    )
    assert via_mcp == {"sbc_name": "pi", **expected}
    assert [h["agent_name"] for h in via_mcp["holders_since"]] == ["w", "z", "y"]
    assert via_mcp["actions_since"] == [
        {"actor": "cli:bob", "counts": {"update_sbc": 1}}
    ]
    assert via_mcp["warning"].endswith(
        "ended without a statement (force-released); state unknown"
    )
    # The retention horizon is the configured one on every surface: a
    # since older than it is incomplete history.
    assert via_mcp["history_complete"] is (since_days != RETENTION_DAYS + 1)


@pytest.mark.parametrize("bad", ["not a time", "9999-12-31T23:59:59-05:00"])
def test_unreadable_activity_time_on_every_surface(lab, bad):
    """#101: counted at an unknown time; no surface fails."""
    manager, config_path = lab
    manager.db.execute_modify(
        "UPDATE audit_log SET logged_at = ? WHERE actor = 'cli:bob'", (bad,)
    )
    via_mcp = _mcp(config_path, manager, custody_id="agent-x")
    assert via_mcp == _cli(config_path, "agent-x", None)
    assert via_mcp == _rest(config_path, "agent-x", None)
    bob = [{"actor": "cli:bob", "counts": {"update_sbc": 1}}]
    assert via_mcp["actions_since"] == bob
    assert [p["actions"] for p in via_mcp["actions_by_period"]] == [bob]
    assert via_mcp["actions_by_period"][0]["time_unknown"] is True
    text = CliRunner().invoke(
        main, ["-c", str(config_path), "custody", "pi", "--custody-id", "agent-x"]
    )
    assert text.exit_code == 0, text.output
    assert "cli:bob" in text.output
    app = create_app(load_config(config_path))
    app.config["TESTING"] = True
    page = app.test_client().get("/sbc/pi")  # shows the same block
    assert page.status_code == 200 and b"cli:bob" in page.data


class TestExtremeSince:
    """A since with no UTC time (year 1 east of UTC, 9999 west of it) is
    invalid on every surface; year 1 in UTC is a valid since."""

    OUT_OF_RANGE = ["0001-01-01T00:00:00+05:00", "9999-12-31T23:59:59.999999-05:00"]

    @pytest.mark.parametrize("since", OUT_OF_RANGE)
    def test_mcp(self, lab, since):
        manager, config_path = lab
        assert _mcp(config_path, manager, since=since)["error"] == "invalid_since"

    @pytest.mark.parametrize("since", OUT_OF_RANGE)
    def test_rest(self, lab, since):
        _, config_path = lab
        app = create_app(load_config(config_path))
        app.config["TESTING"] = True
        resp = app.test_client().get(
            "/api/claims/pi/custody", query_string={"since": since}
        )
        assert resp.status_code == 400
        assert resp.get_json()["error"] == "invalid_since"

    @pytest.mark.parametrize("since", OUT_OF_RANGE)
    def test_cli(self, lab, since):
        _, config_path = lab
        result = CliRunner().invoke(
            main, ["-c", str(config_path), "custody", "pi", "--since", since]
        )
        assert result.exit_code == 2, result.output
        assert "--since" in result.output

    def test_year_one_utc_on_every_surface(self, lab):
        """Shown in local time where it can be, else in UTC (the CLI)."""
        manager, config_path = lab
        since = "0001-01-01T00:00:00Z"
        via_mcp = _mcp(config_path, manager, custody_id="agent-x", since=since)
        assert via_mcp == _cli(config_path, "agent-x", since)
        assert via_mcp == _rest(config_path, "agent-x", since)
        assert via_mcp["baseline"] == "0001-01-01T00:00:00.000000Z"
        text = CliRunner().invoke(
            main, ["-c", str(config_path), "custody", "pi", "--since", since]
        )
        assert text.exit_code == 0, text.output
        assert "01-01 00:00:00 UTC" in text.output


def test_three_surfaces_agree_on_the_default_identity(lab):
    """Without a custody_id, each surface reports for its caller's open
    claim's custody_id when the caller holds the board: the same block on
    all three, which never lists the caller's own claim as a holder.

    One claim with custody_id "task" is handed to each surface's caller
    in turn (its session rewritten), so the database is the same for
    every read."""
    from labctl import cli, mcp_server

    manager, config_path = lab
    manager.release_claim("pi", "mcp-stdio:w")
    manager.claim_sbc(
        sbc_name="pi",
        agent_name="t",
        session_id="mcp-stdio:t",
        session_kind="mcp-stdio",
        duration_seconds=600,
        reason="r",
        custody_id="task",
    )
    manager.release_claim("pi", "mcp-stdio:t")
    claim = manager.claim_sbc(
        sbc_name="pi",
        agent_name="t",
        session_id="mcp-stdio:t",
        session_kind="mcp-stdio",
        duration_seconds=600,
        reason="r",
        custody_id="task",
    )

    def hand_to(session, kind):
        manager.db.execute_modify(
            "UPDATE claims SET session_id = ?, session_kind = ? WHERE id = ?",
            (session, kind, claim.id),
        )

    hand_to("mcp-stdio:77-1", "mcp-stdio")
    with (
        patch.object(mcp_server, "_SESSION_ID", "mcp-stdio:77-1"),
        patch.object(mcp_server, "_SESSION_KIND", "mcp-stdio"),
    ):
        via_mcp = _mcp(config_path, manager)
    hand_to(cli._cli_session_id(), "cli")
    result = CliRunner().invoke(
        main, ["-c", str(config_path), "custody", "pi", "--json"]
    )
    assert result.exit_code == 0, result.output
    via_cli = json.loads(result.output)
    hand_to("web:anonymous", "web")
    app = create_app(load_config(config_path))
    app.config["TESTING"] = True
    via_rest = app.test_client().get("/api/claims/pi/custody").get_json()

    expected = {
        "sbc_name": "pi",
        **manager.get_custody("pi", "task", full=True, retention_days=RETENTION_DAYS),
    }
    assert via_mcp == via_cli == via_rest == expected
    assert expected["activity_since_your_release"] is False
    assert "task" not in [h["custody_id"] for h in expected["holders_since"]]


# ---------------------------------------------------------------------------
# Every surface, edge by edge: existing callers, invalid input, claims that
# ended without a statement, agreement, claims disabled, size caps.
# ---------------------------------------------------------------------------


def _write_config(tmp_path, enabled=True):
    db = tmp_path / "lab.db"
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        f"database_path: {db}\n"
        "claims:\n"
        f"  enabled: {'true' if enabled else 'false'}\n"
        "  default_duration_minutes: 30\n"
        "  max_duration_minutes: 60\n"
        "  min_duration_minutes: 1\n"
        "  grace_period_seconds: 0\n"
        "  auto_prune_released_after_days: 30\n"
    )
    return db, cfg


@pytest.fixture
def env(tmp_path):
    db, cfg = _write_config(tmp_path)
    manager = get_manager(db)
    for name in ("a", "b", "c"):
        manager.create_sbc(name=name)
    for name in ("a", "b"):
        sbc = manager.get_sbc_by_name(name)
        manager.assign_power_plug(sbc.id, PlugType.TASMOTA, "10.0.0.5", 1)
    return manager, cfg


def _mcp_patches(manager, cfg, session="mcp-stdio:surfaces"):
    from labctl import mcp_server

    return (
        patch.object(mcp_server, "_get_manager", return_value=manager),
        patch.object(mcp_server, "_get_config", return_value=load_config(cfg)),
        patch.object(mcp_server, "_SESSION_ID", session),
        patch.object(mcp_server, "_SESSION_KIND", "mcp-stdio"),
        patch.object(mcp_server, "_AGENT_NAME", "surfaces-agent"),
    )


def _call_mcp(manager, cfg, tool, session="mcp-stdio:surfaces", **kw):
    from labctl import mcp_server

    p = _mcp_patches(manager, cfg, session)
    with p[0], p[1], p[2], p[3], p[4]:
        return json.loads(getattr(mcp_server, tool)(**kw))


def _run_cli(cfg, *args):
    return CliRunner().invoke(main, ["-c", str(cfg), *args])


def _rest_client(cfg):
    app = create_app(load_config(cfg))
    app.config["TESTING"] = True
    return app.test_client()


def _expire(manager, sbc):
    """Make the open claim on ``sbc`` expired long ago (no statement)."""
    past = timeutil.now() - timedelta(minutes=5)
    with manager.db.connect() as conn:
        conn.execute(
            "UPDATE claims SET expires_at = ? WHERE released_at IS NULL",
            (manager._fmt_ts(past),),
        )


# ---------------------------------------------------------------- old callers


class TestExistingCallers:
    def test_mcp_results_only_gain_keys(self, env):
        manager, cfg = env
        c = _call_mcp(manager, cfg, "claim_sbc", sbc_name="c", duration_minutes=5)
        assert {"status", "sbc_name", "claim"} <= set(c)
        assert c["status"] == "claimed"
        r = _call_mcp(manager, cfg, "release_sbc", sbc_name="c")
        assert r["status"] == "released" and r["sbc_name"] == "c"
        assert r["statement"]["functional"] == "unknown"

    def test_cli_output_first_line_unchanged(self, env):
        manager, cfg = env
        res = _run_cli(cfg, "claim", "c", "-r", "x", "-d", "5m")
        assert res.exit_code == 0, res.output
        assert res.output.splitlines()[0].startswith("Claimed 'c' as ")
        res = _run_cli(cfg, "release", "c")
        assert res.exit_code == 0, res.output
        assert res.output.splitlines()[0] == "Released claim on 'c'"

    def test_rest_results_only_gain_keys(self, tmp_path):
        _, client, manager = _make(tmp_path)
        manager.create_sbc(name="d")
        resp = client.post("/api/claims/d", json={"reason": "r"}, headers=OP)
        assert resp.status_code == 201
        body = resp.get_json()
        assert body["status"] == "claimed" and "claim" in body
        resp = client.post("/api/claims/d/release", headers=OP)
        assert resp.status_code == 200
        assert resp.get_json()["status"] == "released"
        # No body at all (not JSON) still releases.
        client.post("/api/claims/d", json={"reason": "r"}, headers=OP)
        resp = client.post("/api/claims/d/release", headers=OP, data="")
        assert resp.status_code == 200


# ---------------------------------------------------------- invalid input


BAD_STATEMENTS = [
    ({"summary": "x" * 2049}, "summary"),
    ({"summary": "é" * 1025}, "summary"),
    ({"functional_state": "x" * 1025}, "functional_state"),
    ({"functional": "maybe"}, "functional"),
    ({"fingerprint": {f"k{i}": "v" for i in range(33)}}, "fingerprint"),
    ({"fingerprint": {"k": "v" * 2048}}, "fingerprint"),
    ({"fingerprint": {"k": 1}}, "fingerprint"),
]


class TestInvalidEverywhere:
    @pytest.mark.parametrize("bad", ["x" * 129, "a​b", "a\nb"])
    def test_custody_id_mcp(self, env, bad):
        manager, cfg = env
        r = _call_mcp(manager, cfg, "claim_sbc", sbc_name="c", custody_id=bad)
        assert r["error"] == "invalid_custody_id"
        assert manager.get_active_claim("c") is None

    @pytest.mark.parametrize("bad", ["x" * 129, "a​b"])
    def test_custody_id_cli(self, env, bad):
        manager, cfg = env
        res = _run_cli(cfg, "claim", "c", "-r", "x", "--custody-id", bad)
        assert res.exit_code != 0
        assert manager.get_active_claim("c") is None

    @pytest.mark.parametrize("bad", ["x" * 129, "a​b", 5, ["x"]])
    def test_custody_id_rest(self, tmp_path, bad):
        _, client, manager = _make(tmp_path)
        manager.create_sbc(name="d")
        resp = client.post(
            "/api/claims/d", json={"reason": "r", "custody_id": bad}, headers=OP
        )
        assert resp.status_code == 400
        assert resp.get_json()["error"] == "invalid_custody_id"
        assert manager.get_active_claim("d") is None

    @pytest.mark.parametrize("kw,field", BAD_STATEMENTS)
    def test_statement_mcp(self, env, kw, field):
        manager, cfg = env
        _call_mcp(manager, cfg, "claim_sbc", sbc_name="c", duration_minutes=5)
        r = _call_mcp(manager, cfg, "release_sbc", sbc_name="c", **kw)
        assert r["error"] == "invalid_release_statement" and r["field"] == field
        assert manager.get_active_claim("c") is not None

    @pytest.mark.parametrize("kw,field", BAD_STATEMENTS)
    def test_statement_rest(self, tmp_path, kw, field):
        _, client, manager = _make(tmp_path)
        manager.create_sbc(name="d")
        client.post("/api/claims/d", json={"reason": "r"}, headers=OP)
        resp = client.post("/api/claims/d/release", json=kw, headers=OP)
        assert resp.status_code == 400
        assert resp.get_json()["field"] == field
        assert manager.get_active_claim("d") is not None

    @pytest.mark.parametrize(
        "args",
        [
            ["--summary", "x" * 2049],
            ["--functional-state", "x" * 1025],
            ["--functional", "maybe"],
            ["--fingerprint", "noequals"],
            ["--fingerprint", "=v"],
            ["--fingerprint", "k=" + "v" * 2048],
            *[[a for i in range(33) for a in ("--fingerprint", f"k{i}=v")]],
        ],
    )
    def test_statement_cli(self, env, args):
        manager, cfg = env
        assert _run_cli(cfg, "claim", "c", "-r", "x").exit_code == 0
        res = _run_cli(cfg, "release", "c", *args)
        assert res.exit_code != 0, res.output
        assert manager.get_active_claim("c") is not None


# ------------------------------------------------- expired, no statement


class TestExpiredSeenEverywhere:
    def _expired_holder(self, manager):
        manager.claim_sbc(
            sbc_name="c",
            agent_name="gone",
            session_id="mcp-stdio:gone",
            session_kind="mcp-stdio",
            duration_seconds=60,
            reason="r",
        )
        _expire(manager, "c")

    def test_mcp(self, env):
        manager, cfg = env
        self._expired_holder(manager)
        r = _call_mcp(manager, cfg, "claim_sbc", sbc_name="c", duration_minutes=5)
        assert r["status"] == "claimed"
        assert "ended without a statement (expired)" in r["custody"]["warning"]

    def test_cli(self, env):
        manager, cfg = env
        self._expired_holder(manager)
        res = _run_cli(cfg, "claim", "c", "-r", "x")
        assert res.exit_code == 0, res.output
        assert "ended without a statement (expired)" in res.output
        assert "gone" in res.output

    def test_rest(self, env):
        manager, cfg = env
        self._expired_holder(manager)
        resp = _rest_client(cfg).post("/api/claims/c", json={"reason": "r"})
        assert resp.status_code == 201, resp.data
        custody = resp.get_json()["custody"]
        assert "ended without a statement (expired)" in custody["warning"]


# ---------------------------------------------------------- agreement


def _three_surfaces(manager, cfg, custody_id, since=None, sbc="a"):
    kw = {"custody_id": custody_id}
    if since:
        kw["since"] = since
    via_mcp = _call_mcp(manager, cfg, "get_custody", sbc_name=sbc, **kw)
    args = ["custody", sbc, "--json", "--custody-id", custody_id]
    if since:
        args += ["--since", since]
    res = _run_cli(cfg, *args)
    assert res.exit_code == 0, res.output
    via_cli = json.loads(res.output)
    resp = _rest_client(cfg).get(f"/api/claims/{sbc}/custody", query_string=kw)
    assert resp.status_code == 200
    via_rest = resp.get_json()
    return via_mcp, via_cli, via_rest


class TestAgreement:
    def test_no_baseline(self, env):
        manager, cfg = env
        m, c, r = _three_surfaces(manager, cfg, "never-seen")
        assert m == c == r
        assert m["baseline"] is None and m["history_complete"] is False
        assert m["activity_since_your_release"] is True

    def test_shared_hardware_action(self, env):
        manager, cfg = env
        manager.claim_sbc(
            sbc_name="a",
            agent_name="t",
            session_id="s1",
            session_kind="mcp-stdio",
            duration_seconds=60,
            reason="r",
            custody_id="task",
        )
        manager.release_claim("a", "s1")
        with audit.activity_context("cli:bob", "cli"):
            audit.Target(manager.db, manager.get_sbc_by_name("b")).record(
                "power_cycle", "ok"
            )
        m, c, r = _three_surfaces(manager, cfg, "task")
        assert m == c == r
        assert m["activity_since_your_release"] is True
        assert m["actions_since"][0]["actor"] == "cli:bob"

    def test_since(self, env):
        manager, cfg = env
        since = timeutil.iso(timeutil.now() - timedelta(hours=1))
        m, c, r = _three_surfaces(manager, cfg, "task", since)
        assert m == c == r

    def test_mcp_and_rest_compact_claim_blocks_agree(self, env):
        manager, cfg = env
        manager.claim_sbc(
            sbc_name="c",
            agent_name="y",
            session_id="sy",
            session_kind="mcp-stdio",
            duration_seconds=60,
            reason="r",
        )
        manager.release_claim("c", "sy")
        via_mcp = _call_mcp(manager, cfg, "claim_sbc", sbc_name="c", custody_id="T")[
            "custody"
        ]
        _call_mcp(manager, cfg, "release_sbc", sbc_name="c")
        resp = _rest_client(cfg).post(
            "/api/claims/c", json={"reason": "r", "custody_id": "T"}
        )
        via_rest = resp.get_json()["custody"]
        # Between them only T's own claim: REST sees no activity.
        assert via_mcp["activity_since_your_release"] is True
        assert via_rest["activity_since_your_release"] is False
        assert len(json.dumps(via_rest)) < 200


# ---------------------------------------------------------- claims off


class TestClaimsDisabled:
    def test_get_custody_everywhere(self, tmp_path):
        db, cfg = _write_config(tmp_path, enabled=False)
        manager = get_manager(db)
        manager.create_sbc(name="a")
        with audit.activity_context("cli:bob", "cli"):
            audit.Target(manager.db, manager.get_sbc_by_name("a")).record(
                "power_on", "ok"
            )
        m, c, r = _three_surfaces(manager, cfg, "x")
        assert m == c == r
        assert m["actions_since"][0]["actor"] == "cli:bob"

    def test_claim_everywhere_has_custody(self, tmp_path):
        db, cfg = _write_config(tmp_path, enabled=False)
        manager = get_manager(db)
        manager.create_sbc(name="a")
        r = _call_mcp(manager, cfg, "claim_sbc", sbc_name="a", duration_minutes=5)
        assert "custody" in r
        _call_mcp(manager, cfg, "release_sbc", sbc_name="a")
        res = _run_cli(cfg, "claim", "a", "-r", "x")
        assert res.exit_code == 0 and "Custody" in res.output
        assert _run_cli(cfg, "release", "a").exit_code == 0
        resp = _rest_client(cfg).post("/api/claims/a", json={"reason": "r"})
        assert resp.status_code == 201 and "custody" in resp.get_json()


# ---------------------------------------------------------- errors


class TestGetCustodyErrors:
    def test_mcp(self, env):
        manager, cfg = env
        assert _call_mcp(manager, cfg, "get_custody", sbc_name="zz")["error"] == (
            "unknown_sbc"
        )
        assert (
            _call_mcp(manager, cfg, "get_custody", sbc_name="a", since="nope")["error"]
            == "invalid_since"
        )

    def test_cli(self, env):
        manager, cfg = env
        res = _run_cli(cfg, "custody", "zz")
        assert res.exit_code == 1
        res = _run_cli(cfg, "custody", "a", "--since", "nope")
        assert res.exit_code == 2

    def test_rest(self, env):
        manager, cfg = env
        client = _rest_client(cfg)
        assert client.get("/api/claims/zz/custody").status_code == 404
        resp = client.get("/api/claims/a/custody?since=nope")
        assert resp.status_code == 400
        assert resp.get_json()["error"] == "invalid_since"


# ---------------------------------------------------------- REST auth


class TestRestAuth:
    def test_roles(self, tmp_path):
        _, client, manager = _make(tmp_path)
        manager.create_sbc(name="d")
        assert client.get("/api/claims/d/custody").status_code == 401
        resp = client.get("/api/claims/d/custody", headers=BOT)
        assert resp.status_code == 200
        resp = client.post("/api/claims/d", json={"reason": "r"}, headers=BOT)
        assert resp.status_code == 201
        assert manager.get_active_claim("d").custody_id == "api:bot"
        resp = client.post(
            "/api/claims/d/release", json={"functional": "yes"}, headers=BOT
        )
        assert resp.status_code == 200
        bot = client.get("/api/claims/d/custody", headers=BOT).get_json()
        assert bot["activity_since_your_release"] is False
        op = client.get("/api/claims/d/custody", headers=OP).get_json()
        assert op["activity_since_your_release"] is True
        # Unauthenticated release with a statement is 401, nothing recorded.
        resp = client.post("/api/claims/d/release", json={"functional": "no"})
        assert resp.status_code == 401


# ---------------------------------------------------- leakage / order


class TestLeakage:
    def test_cli_actor_does_not_leak_into_later_direct_claims(self, env):
        """labctl.cli.main scopes its audit actor to the invocation: a
        later direct claim in the same process derives its own custody
        identity, not cli:<user>."""
        manager, cfg = env
        assert _run_cli(cfg, "custody", "a").exit_code == 0
        claim = manager.claim_sbc(
            sbc_name="c",
            agent_name="w",
            session_id="web:zed",
            session_kind="web",
            duration_seconds=60,
            reason="r",
            owner="zed",
        )
        assert claim.custody_id == "api:zed", audit.current_actor()


class TestSizeOnClaimSurfaces:
    def _crowd(self, manager):
        from labctl.core.models import ReleaseStatement

        manager.claim_sbc(
            sbc_name="c",
            agent_name="me",
            session_id="s0",
            session_kind="mcp-stdio",
            duration_seconds=60,
            reason="r",
            custody_id="T",
        )
        manager.release_claim("c", "s0")
        for i in range(8):
            manager.claim_sbc(
                sbc_name="c",
                agent_name="x" * 100,
                session_id=f"s{i+1}",
                session_kind="mcp-stdio",
                duration_seconds=60,
                reason="r" * 500,
            )
            manager.release_claim(
                "c",
                f"s{i+1}",
                statement=ReleaseStatement(
                    summary="s" * 2000,
                    functional_state="f" * 1000,
                    functional="no",
                    fingerprint={f"k{j}": "v" * 50 for j in range(30)},
                ),
            )

    def test_mcp_claim_block_capped(self, env):
        manager, cfg = env
        self._crowd(manager)
        r = _call_mcp(manager, cfg, "claim_sbc", sbc_name="c", custody_id="T")
        block = r["custody"]
        assert len(json.dumps(block).encode()) <= 1536
        assert len(block["holders_since"]) <= 5
        assert "get_custody" in json.dumps(block)

    def test_rest_claim_block_capped(self, env):
        manager, cfg = env
        self._crowd(manager)
        resp = _rest_client(cfg).post(
            "/api/claims/c", json={"reason": "r", "custody_id": "T"}
        )
        block = resp.get_json()["custody"]
        assert len(json.dumps(block).encode()) <= 1536

    def test_cli_notice_short(self, env):
        manager, cfg = env
        self._crowd(manager)
        res = _run_cli(cfg, "claim", "c", "-r", "x", "--custody-id", "T")
        assert res.exit_code == 0, res.output
        # The compact block: at most 5 holders, fewer when they don't fit
        # its size; the rest are counted.
        shown = res.output.count("  held by ")
        assert 1 <= shown <= 5
        assert f"+{8 - shown} more holder(s)" in res.output


class TestSessionExitEnd:
    """An MCP server's exit ends its session's claims as session-lost: the
    holder made no statement, so every surface tells the next claimant
    the state is unknown."""

    def _exit_with_claim(self, manager, cfg):
        from labctl import mcp_server

        session = "mcp-stdio:exiting"
        r = _call_mcp(
            manager,
            cfg,
            "claim_sbc",
            session=session,
            sbc_name="c",
            agent_name="exiting",
            hold="session",
        )
        assert r["status"] == "claimed", r
        p = _mcp_patches(manager, cfg, session)
        with p[0], p[1], p[2], p[3], p[4]:
            mcp_server._release_session_claims()
        assert manager.get_active_claim("c") is None
        return session

    def test_next_claimant_is_warned_on_every_surface(self, env):
        manager, cfg = env
        session = self._exit_with_claim(manager, cfg)
        expected = "ended without a statement (session-lost); state unknown"
        nxt = _call_mcp(
            manager, cfg, "claim_sbc", session="mcp-stdio:next", sbc_name="c"
        )
        [holder] = nxt["custody"]["holders_since"]
        assert holder["custody_id"] == session
        assert holder["statement"] is None
        assert holder["ended"] == "session-lost"
        assert nxt["custody"]["warning"] == f"last holder exiting {expected}"
        _call_mcp(manager, cfg, "release_sbc", session="mcp-stdio:next", sbc_name="c")
        m, c, r = _three_surfaces(manager, cfg, "someone-else", sbc="c")
        assert m == c == r
        assert [h["ended"] for h in m["holders_since"]] == ["released", "session-lost"]
        assert m["holders_since"][1]["note"] == expected

    def test_recorded_as_session_lost_by_daemon_mcp(self, env):
        manager, cfg = env
        self._exit_with_claim(manager, cfg)
        rows = manager.db.execute(
            "SELECT action, actor, source FROM audit_log"
            " WHERE action IN ('release', 'session_lost')"
        )
        assert [(r["action"], r["actor"], r["source"]) for r in rows] == [
            ("session_lost", "daemon:mcp", "daemon")
        ]
        # The claim's end is not an action on the board.
        full = manager.get_custody("c", "someone-else", full=True)
        assert all(a["actor"] != "daemon:mcp" for a in full["actions_since"])

    def test_cli_claims_stats_count_session_lost(self, env):
        manager, cfg = env
        self._exit_with_claim(manager, cfg)
        res = _run_cli(cfg, "claims", "stats")
        assert res.exit_code == 0, res.output
        assert "Session-lost:   1" in res.output


class TestRestReleaseBody:
    def test_statement_not_sent_as_json_is_not_dropped(self, env):
        """A JSON statement sent with a form content type is applied."""
        manager, cfg = env
        client = _rest_client(cfg)
        assert client.post("/api/claims/c", json={"reason": "r"}).status_code == 201
        resp = client.post(
            "/api/claims/c/release",
            data=json.dumps({"functional": "no", "summary": "broke it"}),
            content_type="application/x-www-form-urlencoded",
        )
        assert resp.status_code == 200, resp.data
        assert resp.get_json()["statement"]["functional"] == "no"

    def test_form_body_is_refused(self, env):
        manager, cfg = env
        client = _rest_client(cfg)
        assert client.post("/api/claims/c", json={"reason": "r"}).status_code == 201
        resp = client.post(
            "/api/claims/c/release",
            data="functional=no",
            content_type="application/x-www-form-urlencoded",
        )
        assert resp.status_code == 400, resp.data
        assert resp.get_json()["error"] == "invalid_release_statement"
        assert manager.get_active_claim("c") is not None


class TestMoreInputs:
    @pytest.mark.parametrize("bad", [5, ["x"], {"a": 1}, True])
    def test_mcp_get_custody_non_string_custody_id(self, env, bad):
        manager, cfg = env
        r = _call_mcp(manager, cfg, "get_custody", sbc_name="c", custody_id=bad)
        assert r.get("error") == "invalid_custody_id", r

    def test_functional_is_case_insensitive_everywhere(self, env):
        manager, cfg = env
        _call_mcp(manager, cfg, "claim_sbc", sbc_name="c", duration_minutes=5)
        rel = _call_mcp(manager, cfg, "release_sbc", sbc_name="c", functional="YES")
        assert rel["statement"]["functional"] == "yes", rel
        client = _rest_client(cfg)
        client.post("/api/claims/c", json={"reason": "r"})
        resp = client.post("/api/claims/c/release", json={"functional": "No"})
        assert resp.get_json()["statement"]["functional"] == "no", resp.data
        assert _run_cli(cfg, "claim", "c", "-r", "x").exit_code == 0
        res = _run_cli(cfg, "release", "c", "--functional", "UNKNOWN")
        assert res.exit_code == 0, res.output
        assert "functional=unknown" in res.output

    @pytest.mark.parametrize("since", ["yesterday", "2026-13-01T00:00:00Z", ""])
    def test_invalid_since_every_surface(self, env, since):
        manager, cfg = env
        r = _call_mcp(manager, cfg, "get_custody", sbc_name="c", since=since)
        rest = _rest_client(cfg).get(
            "/api/claims/c/custody", query_string={"since": since}
        )
        res = _run_cli(cfg, "custody", "c", "--since", since)
        if since == "":
            # A blank since means the same on every surface.
            ok = ("error" not in r, rest.status_code == 200, res.exit_code == 0)
            assert len(set(ok)) == 1, (r, rest.data, res.output)
            return
        assert r["error"] == "invalid_since"
        assert rest.status_code == 400
        assert rest.get_json()["error"] == "invalid_since"
        assert res.exit_code == 2


class TestIdentityAgreement:
    def test_padded_custody_id_is_one_identity_everywhere(self, env):
        manager, cfg = env
        r = _call_mcp(
            manager,
            cfg,
            "claim_sbc",
            sbc_name="c",
            duration_minutes=5,
            custody_id="  task-7  ",
        )
        assert r["claim"]["custody_id"] == "task-7"
        _call_mcp(manager, cfg, "release_sbc", sbc_name="c", functional="yes")
        m, c, rr = _three_surfaces(manager, cfg, "  task-7  ", sbc="c")
        assert m == c == rr
        assert m["activity_since_your_release"] is False, m

    def test_zero_width_custody_id_lookup_agrees(self, env):
        manager, cfg = env
        m, c, rr = _three_surfaces(manager, cfg, "a\u200bb", sbc="c")
        assert m == c == rr

    def test_agree_with_active_foreign_claim_and_cli_action(self, env):
        manager, cfg = env
        _call_mcp(
            manager, cfg, "claim_sbc", sbc_name="c", duration_minutes=5, custody_id="T"
        )
        _call_mcp(manager, cfg, "release_sbc", sbc_name="c", summary="done")
        with audit.activity_context("cli:bob", "cli"):
            manager.update_sbc(manager.get_sbc_by_name("c").id, description="moved")
        _call_mcp(
            manager,
            cfg,
            "claim_sbc",
            session="mcp-stdio:other",
            sbc_name="c",
            duration_minutes=5,
        )
        m, c, rr = _three_surfaces(manager, cfg, "T", sbc="c")
        assert m == c == rr
        assert m["activity_since_your_release"] is True
        assert m["holders_since"][0]["ended"] == "active"


class TestRestReleaseRoles:
    def test_other_agent_cannot_release_with_statement(self, tmp_path):
        _, client, manager = _make(tmp_path)
        manager.create_sbc(name="d")
        resp = client.post("/api/claims/d", json={"reason": "r"}, headers=BOT)
        assert resp.status_code == 201
        for headers in (BOT2, OP):  # release is the claimant's alone
            resp = client.post(
                "/api/claims/d/release", json={"functional": "no"}, headers=headers
            )
            assert resp.status_code == 403
            assert manager.get_active_claim("d") is not None

    def test_custody_command_records_nothing(self, env):
        manager, cfg = env
        before = manager.db.execute_one("SELECT COUNT(*) AS n FROM audit_log")["n"]
        assert _run_cli(cfg, "custody", "c").exit_code == 0
        after = manager.db.execute_one("SELECT COUNT(*) AS n FROM audit_log")["n"]
        assert before == after
