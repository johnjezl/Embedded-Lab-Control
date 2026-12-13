"""The acknowledgement's MCP arguments through the SDK (#86, D018 9).

``claim_sbc(acknowledge_nonfunctional)`` and
``update_sbc(custody_ack_required)`` are strict booleans: a client's
``"yes"``, ``"on"``, ``1`` or ``"1"`` must not be read as true. Calling the
tool functions directly skips the SDK's argument validation, so these
tests go through ``mcp.call_tool`` as a client's call does. The SDK's
JSON pre-parse (FuncMetadata.pre_parse_json) leaves the strings
``"true"``/``"false"`` as strings (a parsed bool is an int, which it
skips), so they are refused too; the string ``"null"`` becomes ``None``.
"""

import json
from contextlib import ExitStack

import pytest

from labctl.core import audit
from labctl.core.manager import get_manager
from labctl.core.models import ReleaseStatement
from tests.integration.test_custody_surfaces import _mcp_patches, _write_config

pytest.importorskip("mcp")

from mcp.server.mcpserver.exceptions import ToolError  # noqa: E402

MCP = "mcp-stdio:surfaces"
REFUSED = ["yes", "on", 1, "1", "true", "false", "True", 0, "0", [], {}]


@pytest.fixture
def env(tmp_path):
    db, cfg = _write_config(tmp_path)
    manager = get_manager(db)
    for name in ("a", "b"):
        manager.create_sbc(name=name)
    return manager, cfg


def _sdk(manager, cfg, tool, args):
    """``tool`` called as a client calls it, through the SDK: the parsed
    first content block, or the SDK's ToolError (which the server sends as
    an error result)."""
    import anyio

    from labctl import mcp_server

    with ExitStack() as stack:
        for p in _mcp_patches(manager, cfg, MCP):
            stack.enter_context(p)
        result = anyio.run(mcp_server.mcp.call_tool, tool, args)
    text = result.content[0].text
    try:
        return json.loads(text)
    except ValueError:
        return text


def _broken_and_required(manager):
    """Board a: setting on, last released as not functional."""
    manager.claim_sbc(
        "a",
        "breaker",
        "mcp-stdio:breaker",
        "mcp-stdio",
        600,
        "work",
        grace_seconds=0,
        acknowledge_nonfunctional=True,
    )
    manager.release_claim(
        "a",
        "mcp-stdio:breaker",
        statement=ReleaseStatement(functional="no", functional_state="dead"),
    )
    manager.update_sbc(manager.get_sbc_by_name("a").id, custody_ack_required=True)


def _rows(manager):
    return [
        (r["action"], r["entity_name"], r["details"])
        for r in audit.query_events(manager.db, limit=1000, order_desc=False)
    ]


def _details(row):
    return json.loads(row[2]) if row[2] else None


class TestClaimFlag:
    def test_true_acknowledges(self, env):
        manager, cfg = env
        _broken_and_required(manager)
        r = _sdk(
            manager,
            cfg,
            "claim_sbc",
            {"sbc_name": "a", "acknowledge_nonfunctional": True},
        )
        assert r["status"] == "claimed", r
        assert r["acknowledged_nonfunctional"] is True
        claim_row = _rows(manager)[-1]
        assert claim_row[0] == "claim"
        assert _details(claim_row)["acknowledged_nonfunctional"] is True

    @pytest.mark.parametrize("args", [{}, {"acknowledge_nonfunctional": False}])
    def test_false_or_omitted_is_refused_by_the_gate(self, env, args):
        manager, cfg = env
        _broken_and_required(manager)
        r = _sdk(manager, cfg, "claim_sbc", {"sbc_name": "a", **args})
        assert r["error"] == "nonfunctional_unacknowledged", r
        assert manager.get_open_claim("a") is None
        last = _rows(manager)[-1]
        assert last[0] == "claim_refused"
        assert _details(last)["reason"] == "nonfunctional_unacknowledged"

    @pytest.mark.parametrize("bad", REFUSED + [None, "null"])
    def test_non_boolean_refused_before_the_tool_runs(self, env, bad):
        manager, cfg = env
        _broken_and_required(manager)
        before = _rows(manager)
        with pytest.raises(ToolError, match="valid boolean"):
            _sdk(
                manager,
                cfg,
                "claim_sbc",
                {"sbc_name": "a", "acknowledge_nonfunctional": bad},
            )
        assert manager.get_open_claim("a") is None
        assert _rows(manager) == before  # nothing claimed, refused or recorded

    def test_string_yes_not_read_as_true(self, env):
        """The final review's failing case: "yes" claimed with
        acknowledged_nonfunctional: true."""
        manager, cfg = env
        _broken_and_required(manager)
        with pytest.raises(ToolError):
            _sdk(
                manager,
                cfg,
                "claim_sbc",
                {"sbc_name": "a", "acknowledge_nonfunctional": "yes"},
            )
        assert manager.get_active_claim("a") is None

    def test_setting_off_old_client_unchanged(self, env):
        manager, cfg = env
        _broken_and_required(manager)
        manager.update_sbc(manager.get_sbc_by_name("a").id, custody_ack_required=False)
        r = _sdk(manager, cfg, "claim_sbc", {"sbc_name": "a"})
        assert r["status"] == "claimed" and "acknowledged_nonfunctional" not in r
        assert _details(_rows(manager)[-1]).keys() == {"message"}

    def test_schema_says_boolean_default_false(self):
        import anyio

        from labctl import mcp_server

        tools = {t.name: t for t in anyio.run(mcp_server.mcp.list_tools)}
        prop = tools["claim_sbc"].input_schema["properties"][
            "acknowledge_nonfunctional"
        ]
        assert prop["type"] == "boolean" and prop["default"] is False
        assert "acknowledge_nonfunctional" not in tools["claim_sbc"].input_schema.get(
            "required", []
        )
        prop = tools["update_sbc"].input_schema["properties"]["custody_ack_required"]
        assert {"type": "boolean"} in prop["anyOf"] and {"type": "null"} in prop[
            "anyOf"
        ]
        assert prop["default"] is None


class TestUpdateSetting:
    @pytest.mark.parametrize("value", [True, False])
    def test_booleans_set(self, env, value):
        manager, cfg = env
        manager.update_sbc(
            manager.get_sbc_by_name("a").id, custody_ack_required=not value
        )
        r = _sdk(
            manager, cfg, "update_sbc", {"name": "a", "custody_ack_required": value}
        )
        assert r["updated"]["custody_ack_required"] is value
        assert manager.get_sbc_by_name("a").custody_ack_required is value
        assert _details(_rows(manager)[-1])["message"].endswith(
            f"custody_ack_required={'true' if value else 'false'}"
        )

    @pytest.mark.parametrize(
        "args", [{}, {"custody_ack_required": None}, {"custody_ack_required": "null"}]
    )
    def test_omitted_or_null_leaves_it(self, env, args):
        manager, cfg = env
        manager.update_sbc(manager.get_sbc_by_name("a").id, custody_ack_required=True)
        r = _sdk(manager, cfg, "update_sbc", {"name": "a", "description": "d", **args})
        assert r["updated"]["custody_ack_required"] is True
        assert "custody_ack_required" not in _details(_rows(manager)[-1])["message"]

    @pytest.mark.parametrize("bad", REFUSED)
    def test_non_boolean_refused_before_the_tool_runs(self, env, bad):
        manager, cfg = env
        before = _rows(manager)
        with pytest.raises(ToolError, match="valid boolean"):
            _sdk(
                manager,
                cfg,
                "update_sbc",
                {"name": "a", "description": "changed", "custody_ack_required": bad},
            )
        sbc = manager.get_sbc_by_name("a")
        assert sbc.custody_ack_required is False and sbc.description is None
        assert _rows(manager) == before

    def test_string_on_not_read_as_on(self, env):
        """The final review's failing case."""
        manager, cfg = env
        with pytest.raises(ToolError):
            _sdk(
                manager, cfg, "update_sbc", {"name": "a", "custody_ack_required": "on"}
            )
        assert manager.get_sbc_by_name("a").custody_ack_required is False
