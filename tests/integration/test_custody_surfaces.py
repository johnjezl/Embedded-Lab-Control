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
from labctl.core.models import ReleaseStatement
from labctl.web.app import create_app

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
