"""Claims adopted after an MCP HTTP server restart (#101, D025): a claim
left by a server process that has exited becomes the own claim of the
connection that renews it; two live sessions of a user stay separate."""

import json
import os
import time
from unittest.mock import patch

import pytest

pytest.importorskip("mcp")

from starlette.datastructures import Headers  # noqa: E402

from labctl import mcp_server  # noqa: E402
from labctl.core.config import ClaimsConfig, Config  # noqa: E402
from labctl.core.custody import short_custody_id  # noqa: E402
from labctl.core.database import get_database  # noqa: E402
from labctl.core.manager import ResourceManager  # noqa: E402

# A pid above any pid_max: that server has exited.
OLD = f"mcp-http:{2**30}-1"


class _Context:
    def __init__(self, connection):
        self.headers = Headers({"Mcp-Session-Id": connection})


@pytest.fixture
def lab(tmp_path):
    manager = ResourceManager(get_database(tmp_path / "lab.db"))
    manager.create_sbc(name="pi")
    return manager


@pytest.fixture
def http(lab):
    """call(tool, connection, server=..., user=..., **args)."""
    config = Config()
    config.claims = ClaimsConfig(enabled=True)

    def call(tool, connection, server="mcp-http:2-2", user="alice", **args):
        with (
            patch.object(mcp_server, "_get_manager", return_value=lab),
            patch.object(mcp_server, "_get_config", return_value=config),
            patch.object(mcp_server, "_SESSION_KIND", "mcp-http"),
            patch.object(mcp_server, "_SESSION_ID", server),
            patch.object(mcp_server, "_authenticated_user", return_value=user),
            patch.dict(mcp_server._USER_AGENT_NAMES, clear=True),
        ):
            if tool == "claim_sbc":
                args.setdefault("reason", "r")
            if tool != "release_sbc":
                args["ctx"] = _Context(connection)
            return json.loads(getattr(mcp_server, tool)(sbc_name="pi", **args))

    return call


def _before_restart(http, **args):
    """Alice's agent released the board once and holds it again; its
    claim's custody_id."""
    http("claim_sbc", "old", server=OLD, **args)
    http("release_sbc", "old", server=OLD, functional="yes")
    return http("claim_sbc", "old", server=OLD, **args)["claim"]["custody_id"]


def _holders(block):
    """The holders' custody ids, shortened as a compact block shows them."""
    return [short_custody_id(h["custody_id"]) for h in block.get("holders_since", [])]


@pytest.mark.parametrize("custody_id", ["", "task-42"])
def test_claim_again_after_a_restart(http, custody_id):
    held = _before_restart(http, custody_id=custody_id)
    again = http("claim_sbc", "new")
    assert again["status"] == "already_claimed"
    assert again["claim"]["custody_id"] == held
    assert again["custody"]["activity_since_your_release"] is False
    assert _holders(again["custody"]) == []
    assert "note" not in again
    bare = http("get_custody", "new")
    assert bare["activity_since_your_release"] is False
    assert _holders(bare) == []
    # It stays the caller's identity on the board after the release.
    http("release_sbc", "new", functional="yes")
    after = http("get_custody", "new")
    assert after["activity_since_your_release"] is False
    assert after["baseline"] > bare["baseline"]


def test_renew_adopts(http):
    _before_restart(http)
    assert http("renew_sbc_claim", "new")["status"] == "renewed"
    assert http("get_custody", "new")["activity_since_your_release"] is False


def test_the_same_custody_id_needs_no_first_place(http):
    """Naming the claim's custody_id is saying who you are (D016)."""
    _before_restart(http, custody_id="task-42")
    http("claim_sbc", "new-a")
    again = http("claim_sbc", "new-b", custody_id="task-42", agent_name="b")
    assert again["custody"]["activity_since_your_release"] is False
    assert http("get_custody", "new-b")["activity_since_your_release"] is False


def test_after_a_second_restart(http):
    _before_restart(http)
    http("claim_sbc", "new")
    mcp_server._ADOPTED_CLAIMS.clear()  # in memory: gone with the server
    mcp_server._GIVEN_CUSTODY_IDS.clear()
    third = http("claim_sbc", "newer", server="mcp-http:3-3")
    assert third["custody"]["activity_since_your_release"] is False


def test_reading_does_not_adopt(http):
    """A bare get_custody before the claim is renewed can't tell whose it
    is: still another holder, and the claim is still there to adopt."""
    held = _before_restart(http)
    assert short_custody_id(held) in _holders(http("get_custody", "new"))
    assert mcp_server._ADOPTED_CLAIMS == {}


def test_second_connection_is_another_session(http):
    """Two live sessions of one user stay separate (D015), after a restart
    too: the first to renew the claim has it."""
    held = _before_restart(http)
    http("claim_sbc", "new-a")
    for _ in range(2):  # nor does asking again take it
        other = http("claim_sbc", "new-b")
        assert other["status"] == "already_claimed"
        assert short_custody_id(held) in _holders(other["custody"])
        assert http("renew_sbc_claim", "new-b")["status"] == "renewed"
        block = http("get_custody", "new-b")
        assert block["activity_since_your_release"] is True
        assert short_custody_id(held) in _holders(block)
    assert _holders(http("get_custody", "new-a")) == []


@pytest.mark.parametrize("args", [{"custody_id": "else"}, {"agent_name": "else"}])
def test_a_caller_naming_someone_else_does_not_adopt(http, args):
    held = _before_restart(http)
    other = http("claim_sbc", "new", **args)
    assert other["status"] == "already_claimed"
    assert short_custody_id(held) in _holders(other["custody"])
    # What it said holds for its later bare calls.
    assert http("renew_sbc_claim", "new")["status"] == "renewed"
    http("claim_sbc", "new")
    assert short_custody_id(held) in _holders(http("get_custody", "new"))
    # Nor does it take the claim from the agent that made it.
    mine = http("claim_sbc", "new-a")
    assert mine["custody"]["activity_since_your_release"] is False


def test_the_same_agent_name_adopts(http):
    _before_restart(http, agent_name="agent-a")
    http("claim_sbc", "new", agent_name="agent-a")
    assert http("get_custody", "new")["activity_since_your_release"] is False


def test_claim_through_a_running_server_is_not_adopted(http):
    """Another MCP server process still running: its connections may be
    live, so the claim is another session's."""
    live = f"mcp-http:{os.getpid()}-{int(time.time())}"
    held = http("claim_sbc", "a", server=live)["claim"]["custody_id"]
    other = http("claim_sbc", "b")
    assert other["status"] == "already_claimed"
    assert short_custody_id(held) in _holders(http("get_custody", "b"))


def test_claim_made_over_rest_is_not_adopted(http, lab):
    lab.claim_sbc(
        sbc_name="pi",
        agent_name="alice",
        session_id="web:alice",
        session_kind="web",
        duration_seconds=600,
        reason="r",
        owner="alice",
        custody_id="api:alice",
    )
    other = http("claim_sbc", "new")
    assert other["status"] == "already_claimed"
    assert _holders(other["custody"]) == ["api:alice"]


def test_another_user_is_refused(http):
    _before_restart(http)
    assert http("claim_sbc", "new", user="bob")["error"] == "sbc_claimed"
    assert mcp_server._ADOPTED_CLAIMS == {}


def test_adopted_claims_are_capped(http):
    _before_restart(http)
    mcp_server._ADOPTED_CLAIMS.update({-1: "x", -2: "x"})
    with patch.object(mcp_server, "_ADOPTED_CLAIMS_MAX", 2):
        http("claim_sbc", "new")
    assert len(mcp_server._ADOPTED_CLAIMS) == 2
    assert -1 not in mcp_server._ADOPTED_CLAIMS
