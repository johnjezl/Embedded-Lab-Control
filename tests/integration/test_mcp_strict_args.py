"""MCP arguments arrive as sent, or are refused (#114, #115, #116, D023).

- A text argument is exactly ``str``: for any other annotation the MCP SDK
  runs ``json.loads`` on the string first and keeps a parsed object, list
  or null (FuncMetadata.pre_parse_json).
- A boolean is ``StrictBool``: pydantic otherwise reads "yes", "on" or 1
  as true.

``TestTheRule`` reads every registered tool as the SDK does, so a new tool
that breaks the rule fails here. The other tests go through
``mcp.call_tool``, as a client's call does.
"""

import json
from contextlib import ExitStack
from typing import Annotated, Any, Literal, Optional, Union, get_args, get_origin

import pytest

from labctl.core import audit
from labctl.core.manager import get_manager
from tests.integration.test_custody_surfaces import (
    _mcp_patches,
    _rest_client,
    _run_cli,
    _write_config,
)

pytest.importorskip("mcp")

import anyio  # noqa: E402
from mcp.server.mcpserver import MCPServer  # noqa: E402
from mcp.server.mcpserver.exceptions import ToolError  # noqa: E402
from pydantic import (  # noqa: E402
    BeforeValidator,
    Field,
    Strict,
    StrictBool,
    StringConstraints,
)
from pydantic.fields import FieldInfo  # noqa: E402

from labctl import mcp_server  # noqa: E402

JSONISH = ['{"a": "b"}', "[1, 2]", "null", "42", "true", '"quoted"', " plain "]
NOT_BOOLEANS = ["true", "false", "yes", "1", "on", "no", "off", 1, 0, [], {}]


# ---------------------------------------------------------------------------
# The rule, read from the tools as registered
# ---------------------------------------------------------------------------


def _fields(server) -> dict:
    """(tool, argument) -> the SDK's FieldInfo, for every tool of
    ``server``. ``annotation`` is what pre_parse_json compares with str."""
    return {
        (tool.name, name): info
        for tool in server._tool_manager.list_tools()
        for name, info in tool.fn_metadata.arg_model.model_fields.items()
    }


def _unwrap(annotation, metadata=()) -> tuple:
    """(type, optional, metadata): the type inside any Annotated and
    Optional layers, with the metadata of every layer. A nested Field's
    description isn't metadata; its constraints are."""
    metadata = [
        m
        for item in metadata
        for m in (item.metadata if isinstance(item, FieldInfo) else [item])
    ]
    if get_origin(annotation) is Annotated:
        inner, *more = get_args(annotation)
        base, optional, inner_metadata = _unwrap(inner, more)
        return base, optional, inner_metadata + metadata
    args = get_args(annotation)
    if len(args) == 2 and type(None) in args and get_origin(annotation) is not list:
        (inner,) = [a for a in args if a is not type(None)]
        base, _, inner_metadata = _unwrap(inner)
        return base, True, inner_metadata + metadata
    return annotation, False, metadata


def _problem(annotation, metadata=()) -> Optional[str]:
    """Why an argument of this type breaks the rule, or None. Types are
    allowed by name, so a new kind has to be considered here first.
    Metadata (validators, constraints, a later strict=False) can change
    or loosen a value, so only StrictBool's own is allowed on a boolean
    and none on text."""
    base, optional, metadata = _unwrap(annotation, metadata)
    if base is str:
        if optional:
            return 'optional text must be plain str with a "" default'
        return "text takes no validators or constraints" if metadata else None
    if base is bool:
        strict = [isinstance(m, Strict) and m.strict for m in metadata]
        return None if strict and all(strict) else "a boolean must be StrictBool"
    if base in (int, float, dict) or base == list[str]:
        return None
    return f"unexpected type {base!r}: text must be exactly str"


def _violations(server) -> dict:
    found = {}
    for tool in server._tool_manager.list_tools():
        for arg, field in tool.fn_metadata.arg_model.model_fields.items():
            why = _problem(field.annotation, field.metadata)
            arg = field.alias or arg  # the SDK renames e.g. "json", "schema"
            published = tool.parameters["properties"][arg]
            if field.annotation in (str, bool) and published.get("default", 0) is None:
                why = why or "its default is null, which is refused when sent"
            if why:
                found[f"{tool.name}.{arg}"] = why
    return found


def _is_bool(annotation) -> bool:
    return annotation is bool or any(_is_bool(a) for a in get_args(annotation))


TEXTS = sorted(k for k, f in _fields(mcp_server.mcp).items() if f.annotation is str)
BOOLS = sorted(k for k, f in _fields(mcp_server.mcp).items() if _is_bool(f.annotation))


class TestTheRule:
    def test_every_registered_tool_follows_it(self):
        assert _violations(mcp_server.mcp) == {}, (
            "MCP text arguments are exactly str (optional ones default to "
            '""), booleans are StrictBool: see D023 in docs/DECISIONS.md'
        )

    def test_the_arguments_are_found(self):
        """Guards the checks below against an empty enumeration."""
        assert ("release_sbc", "summary") in TEXTS
        assert ("force_release_sbc", "confirm_token") in TEXTS
        assert BOOLS == [
            ("boot_test", "background"),
            ("boot_test", "stop_on_failure"),
            ("claim_sbc", "acknowledge_nonfunctional"),
            ("flash_image", "no_plug_ok"),
            ("flash_image", "reboot"),
            ("power_on", "no_wait"),
            ("power_samples", "include_samples"),
            ("sdwire_ls", "recursive"),
            ("sdwire_to_host", "force"),
            ("sdwire_update", "no_plug_ok"),
            ("sdwire_update", "reboot"),
            ("serial_capture_start", "append"),
            ("serial_expect_send", "newline"),
            ("serial_send", "newline"),
            ("update_sbc", "custody_ack_required"),
        ]

    @pytest.mark.parametrize(
        "annotation",
        [
            bool,
            Optional[bool],
            Annotated[bool, Field(description="d")],
            Optional[str],
            Union[str, None],
            Annotated[Optional[str], Field(description="d")],
            Union[str, int],
            Literal["a", "b"],
            Any,
            Union[StrictBool, str],
            Union[bool, int],
            list[bool],
            Annotated[StrictBool, Field(strict=False)],
            Annotated[bool, Strict(), Strict(False)],
            Annotated[StrictBool, BeforeValidator(bool)],
            Annotated[Optional[StrictBool], Field(strict=False)],
            Annotated[Optional[StrictBool], BeforeValidator(bool)],
            Optional[Annotated[StrictBool, Field(strict=False)]],
            Annotated[str, BeforeValidator(str)],
            Annotated[str, StringConstraints(strip_whitespace=True)],
            Annotated[str, Field(coerce_numbers_to_str=True)],
        ],
    )
    def test_a_tool_that_breaks_it_is_caught(self, annotation):
        server = MCPServer("bad")

        def bad(value):
            return "ok"

        bad.__annotations__ = {"value": annotation, "return": str}
        server.tool()(bad)
        assert list(_violations(server)) == ["bad.value"]

    def test_a_published_null_default_is_caught(self):
        """``text: str = None`` invites a null that is then refused;
        _TextOrOmittedArg hides it."""
        server = MCPServer("bad")

        @server.tool()
        def bad(
            text: str = None,
            flag: StrictBool = None,
            hidden: mcp_server._TextOrOmittedArg = None,
            maybe: Optional[StrictBool] = None,
        ):
            return "ok"

        assert list(_violations(server)) == ["bad.text", "bad.flag"]

    def test_arguments_the_sdk_renames(self):
        server = MCPServer("renamed")

        @server.tool()
        def renamed(json: str, copy: StrictBool = False, schema: bool = False):
            return "ok"

        assert list(_violations(server)) == ["renamed.schema"]

    @pytest.mark.parametrize(
        "annotation",
        [
            str,
            Annotated[str, Field(description="d")],
            StrictBool,
            Annotated[StrictBool, Field(description="d")],
            Optional[StrictBool],
            Optional[Annotated[StrictBool, Field(description="d")]],
            Optional[Annotated[bool, Field(strict=True)]],
            Annotated[Optional[StrictBool], Field(description="d")],
            int,
            Optional[float],
            Optional[dict],
            list[str],
            Optional[list[str]],
        ],
    )
    def test_a_tool_that_follows_it_is_not(self, annotation):
        server = MCPServer("good")

        def good(value):
            return "ok"

        good.__annotations__ = {"value": annotation, "return": str}
        server.tool()(good)
        assert _violations(server) == {}


# ---------------------------------------------------------------------------
# Every argument, through the SDK
# ---------------------------------------------------------------------------


@pytest.fixture
def received(monkeypatch):
    """``received(tool, arguments)``: what the tool function would be
    called with. The SDK does all its work; only the function is replaced,
    so no tool does anything."""

    def call(name, arguments):
        tool = mcp_server.mcp._tool_manager.get_tool(name)
        calls = []

        def record(**kwargs):
            calls.append(kwargs)
            return "ok"

        monkeypatch.setattr(tool, "fn", record)
        anyio.run(mcp_server.mcp.call_tool, name, arguments)
        (kwargs,) = calls
        return kwargs

    return call


def _required(tool, but) -> dict:
    """Valid values for ``tool``'s required arguments other than ``but``."""
    values = {str: "x", int: 1, float: 1.0}
    return {
        arg: values[f.annotation]
        for (name, arg), f in _fields(mcp_server.mcp).items()
        if name == tool and f.is_required() and arg != but
    }


class TestEveryText:
    @pytest.mark.parametrize("tool,arg", TEXTS)
    def test_arrives_exactly_as_sent(self, received, tool, arg):
        for text in JSONISH:
            got = received(tool, {**_required(tool, arg), arg: text})[arg]
            assert got == text and type(got) is str

    @pytest.mark.parametrize("tool,arg", TEXTS)
    @pytest.mark.parametrize("value", [None, 5, True, {"a": 1}, ["x"]])
    def test_a_non_string_is_refused(self, received, tool, arg, value):
        with pytest.raises(ToolError) as exc:
            received(tool, {**_required(tool, arg), arg: value})
        assert f"\n{arg}\n" in str(exc.value)
        assert "valid string" in str(exc.value)


class TestEveryBoolean:
    NULL_MEANS_OMITTED = {
        ("serial_expect_send", "newline"),
        ("serial_send", "newline"),
        ("update_sbc", "custody_ack_required"),
    }

    @pytest.mark.parametrize("tool,arg", BOOLS)
    def test_true_and_false_arrive(self, received, tool, arg):
        for value in (True, False):
            got = received(tool, {**_required(tool, arg), arg: value})
            assert got[arg] is value

    @pytest.mark.parametrize("tool,arg", BOOLS)
    @pytest.mark.parametrize("value", NOT_BOOLEANS, ids=repr)
    def test_anything_else_is_refused(self, received, tool, arg, value):
        with pytest.raises(ToolError) as exc:
            received(tool, {**_required(tool, arg), arg: value})
        assert f"\n{arg}\n" in str(exc.value)
        assert "valid boolean" in str(exc.value)

    @pytest.mark.parametrize("tool,arg", BOOLS)
    @pytest.mark.parametrize("value", [None, "null"])
    def test_null(self, received, tool, arg, value):
        """Refused, except where leaving the argument out has a meaning of
        its own (#86's custody_ack_required): there null is that."""
        arguments = {**_required(tool, arg), arg: value}
        if (tool, arg) in self.NULL_MEANS_OMITTED:
            assert received(tool, arguments)[arg] is None
        else:
            with pytest.raises(ToolError, match="valid boolean"):
                received(tool, arguments)


class TestSchemas:
    def test_optional_texts_stay_optional(self):
        tools = {t.name: t for t in anyio.run(mcp_server.mcp.list_tools)}
        for tool, arg in (
            ("release_sbc", "summary"),
            ("release_sbc", "functional_state"),
            ("release_sbc", "functional"),
            ("claim_sbc", "agent_name"),
            ("claim_sbc", "custody_id"),
            ("get_custody", "since"),
            ("boot_test", "image"),
            ("force_release_sbc", "confirm_token"),
            ("update_sbc", "rename"),
        ):
            schema = tools[tool].input_schema
            assert arg not in schema.get("required", []), (tool, arg)
            assert schema["properties"][arg]["type"] == "string"
            assert schema["properties"][arg]["default"] == ""
        for tool, arg in (
            ("update_sbc", "project"),
            ("update_sbc", "description"),
            ("serial_send", "data_hex"),
            ("serial_expect_send", "data_hex"),
        ):
            prop = tools[tool].input_schema["properties"][arg]
            assert prop["type"] == "string" and "default" not in prop
            assert arg not in tools[tool].input_schema["required"]


# ---------------------------------------------------------------------------
# The tools themselves, through the SDK
# ---------------------------------------------------------------------------


@pytest.fixture
def env(tmp_path):
    db, cfg = _write_config(tmp_path)
    manager = get_manager(db)
    manager.create_sbc(name="a", project="p", description="d", ssh_user="u")
    return manager, cfg


def _sdk(env, tool, **arguments):
    manager, cfg = env
    with ExitStack() as stack:
        for p in _mcp_patches(manager, cfg):
            stack.enter_context(p)
        result = anyio.run(mcp_server.mcp.call_tool, tool, arguments)
        agent_name = mcp_server._AGENT_NAME
    assert not result.is_error, result
    text = result.content[0].text
    try:
        out = json.loads(text)
    except ValueError:
        return text
    if isinstance(out, dict):
        out["_agent_name_after"] = agent_name
    return out


class TestReleaseStatement:
    @pytest.mark.parametrize("text", ['{"a": "b"}', "[1, 2]", "null", "42"])
    def test_stored_as_sent(self, env, text):
        _sdk(env, "claim_sbc", sbc_name="a", reason=text)
        r = _sdk(env, "release_sbc", sbc_name="a", summary=text, functional_state=text)
        assert r["status"] == "released", r
        assert r["statement"]["summary"] == text
        assert r["statement"]["functional_state"] == text
        row = env[0].db.execute_one("SELECT * FROM claims")
        assert (row["reason"], row["release_summary"]) == (text, text)
        assert row["release_functional_state"] == text

    @pytest.mark.parametrize("text", ['{"a": "b"}', "[]", "null", "42"])
    def test_functional_reaches_labctls_own_check(self, env, text):
        _sdk(env, "claim_sbc", sbc_name="a")
        r = _sdk(env, "release_sbc", sbc_name="a", functional=text)
        assert (r["error"], r["field"]) == ("invalid_release_statement", "functional")
        assert repr(text) in r["message"]
        assert env[0].get_active_claim("a") is not None

    @pytest.mark.parametrize(
        "arguments", [{}, {"summary": "", "functional_state": "", "functional": ""}]
    )
    def test_omitted_or_empty_is_no_statement(self, env, arguments):
        _sdk(env, "claim_sbc", sbc_name="a")
        r = _sdk(env, "release_sbc", sbc_name="a", **arguments)
        assert r["status"] == "released", r
        row = env[0].db.execute_one("SELECT * FROM claims")
        assert row["release_summary"] is None
        assert row["release_functional_state"] is None
        assert row["release_functional"] == "unknown"


class TestOtherTools:
    def test_update_sbc_omitted_empty_and_json_like(self, env):
        manager = env[0]
        _sdk(env, "update_sbc", name="a", status="online")
        sbc = manager.get_sbc_by_name("a")
        assert (sbc.project, sbc.description, sbc.ssh_user) == ("p", "d", "u")
        _sdk(env, "update_sbc", name="a", project="null", description='{"rev": 2}')
        sbc = manager.get_sbc_by_name("a")
        assert (sbc.project, sbc.description) == ("null", '{"rev": 2}')
        # "" clears these two, as before; elsewhere it means not given.
        _sdk(
            env,
            "update_sbc",
            name="a",
            project="",
            description="",
            rename="",
            ssh_user="",
            status="",
        )
        sbc = manager.get_sbc_by_name("a")
        assert not sbc.project and not sbc.description
        assert (sbc.name, sbc.ssh_user, sbc.status.value) == ("a", "u", "online")

    @pytest.mark.parametrize("status", ["null", "bogus"])
    def test_update_sbc_unknown_status(self, env, status):
        out = _sdk(env, "update_sbc", name="a", status=status, description="new")
        assert out == (
            "Error: status must be one of unknown, online, offline, booting, "
            f"error; got {status!r}"
        )
        assert env[0].get_sbc_by_name("a").description == "d"

    def test_omitted_texts_are_stored_as_null(self, env):
        manager = env[0]
        _sdk(env, "add_sbc", name="b")
        _sdk(
            env,
            "set_network_address",
            sbc_name="b",
            address_type="ethernet",
            ip_address="10.0.0.9",
        )
        _sdk(env, "add_serial_device", name="s1", usb_path="1-1")
        # Two ports without an alias: "" would break the unique index.
        for port_type, device in (("console", "/dev/lab/x"), ("debug", "/dev/lab/y")):
            out = _sdk(
                env,
                "assign_serial_port",
                sbc_name="b",
                port_type=port_type,
                device=device,
            )
            assert out.startswith("Assigned"), out
        for query in (
            "SELECT project, description FROM sbcs WHERE name = 'b'",
            "SELECT mac_address, hostname FROM network_addresses",
            "SELECT vendor, model, serial_number FROM serial_devices",
            "SELECT alias FROM serial_ports",
        ):
            for row in manager.db.execute(query):
                assert set(tuple(row)) == {None}, query

    def test_add_sbc_description_as_sent(self, env):
        _sdk(env, "add_sbc", name="b", description="[1, 2]", project="null")
        sbc = env[0].get_sbc_by_name("b")
        assert (sbc.description, sbc.project) == ("[1, 2]", "null")

    @pytest.mark.parametrize(
        "tool,arg",
        [
            ("update_sbc", "project"),
            ("update_sbc", "description"),
            ("serial_send", "data_hex"),
            ("serial_expect_send", "data_hex"),
        ],
    )
    def test_empty_stays_distinct_from_omitted(self, received, tool, arg):
        """data_hex="" sends no bytes (#34); omitted, an empty call sends
        a newline."""
        required = _required(tool, arg)
        assert received(tool, required)[arg] is None
        assert received(tool, {**required, arg: ""})[arg] == ""

    @pytest.mark.confirmation
    def test_an_empty_confirm_token_asks_for_confirmation(self, env):
        _sdk(env, "claim_sbc", sbc_name="a")
        for arguments in ({}, {"confirm_token": ""}):
            r = _sdk(env, "force_release_sbc", sbc_name="a", reason="r", **arguments)
            assert r["status"] == "confirmation_required"
        r = _sdk(
            env, "force_release_sbc", sbc_name="a", reason="r", confirm_token="null"
        )
        assert r["status"] == "confirmation_failed"
        assert env[0].get_active_claim("a") is not None


# ---------------------------------------------------------------------------
# Claim text with no UTF-8 form (#115), on every surface
# ---------------------------------------------------------------------------

BAD = "x\ud800"


def _events(manager):
    return [
        (r["action"], r["details"])
        for r in audit.query_events(manager.db, limit=100, order_desc=False)
    ]


def _post(client, path, body):
    return client.post(
        path, data=json.dumps(body), content_type="application/json"  # \ud800 escaped
    )


class TestClaimTextMcp:
    @pytest.mark.parametrize(
        "arguments,field",
        [
            ({"reason": BAD}, "reason"),
            ({"agent_name": BAD}, "agent_name"),
        ],
    )
    def test_claim_refused(self, env, arguments, field):
        before = _events(env[0])
        r = _sdk(env, "claim_sbc", sbc_name="a", **arguments)
        assert (r["error"], r["field"]) == ("invalid_claim_text", field)
        assert r["message"].startswith(f"{field} is not valid text")
        assert "surrogate" in r["message"]
        assert r["message"].endswith("Nothing was claimed.")
        assert r["_agent_name_after"] == "surfaces-agent"  # not remembered
        assert env[0].get_open_claim("a") is None
        assert _events(env[0]) == before

    def test_context_is_stored_escaped_so_accepted(self, env):
        r = _sdk(env, "claim_sbc", sbc_name="a", context={"k": BAD})
        assert r["status"] == "claimed"
        assert r["claim"]["context"] == {"k": BAD}

    def test_custody_id_refused(self, env):
        r = _sdk(env, "claim_sbc", sbc_name="a", custody_id=BAD)
        assert r["error"] == "invalid_custody_id" and "U+D800" in r["message"]
        assert env[0].get_open_claim("a") is None

    def test_refused_on_a_claim_already_held(self, env):
        _sdk(env, "claim_sbc", sbc_name="a", reason="first")
        r = _sdk(env, "claim_sbc", sbc_name="a", reason=BAD)
        assert r["error"] == "invalid_claim_text"

    def test_release_request_and_force_release(self, env):
        _sdk(env, "claim_sbc", sbc_name="a")
        before = _events(env[0])
        for tool in ("request_sbc_release", "force_release_sbc"):
            r = _sdk(env, tool, sbc_name="a", reason=BAD)
            assert (r["error"], r["field"]) == ("invalid_claim_text", "reason"), tool
        assert env[0].get_active_claim("a") is not None
        assert _events(env[0]) == before

    @pytest.mark.confirmation
    def test_force_release_refused_before_a_token(self, env):
        _sdk(env, "claim_sbc", sbc_name="a")
        r = _sdk(env, "force_release_sbc", sbc_name="a", reason=BAD)
        assert r["error"] == "invalid_claim_text" and "confirm_token" not in r

    def test_non_ascii_accepted(self, env):
        r = _sdk(
            env,
            "claim_sbc",
            sbc_name="a",
            reason="prüfen 🔧",
            agent_name="ü-agent",
            custody_id="aufgabe-ü",
            context={"ü": "🔧"},
        )
        assert r["claim"]["reason"] == "prüfen 🔧"
        assert r["claim"]["agent_name"] == "ü-agent"
        assert r["claim"]["custody_id"] == "aufgabe-ü"


class TestClaimTextCli:
    @pytest.mark.parametrize(
        "args,option",
        [
            (["--reason", BAD], "--reason"),
            (["--reason", "r", "--name", BAD], "--name"),
            (["--reason", "r", "--custody-id", BAD], "--custody-id"),
        ],
    )
    def test_claim_refused(self, env, args, option):
        manager, cfg = env
        res = _run_cli(cfg, "claim", "a", *args)
        assert res.exit_code == 2, res.output
        assert isinstance(res.exception, SystemExit)
        assert f"'{option}'" in res.output
        assert manager.get_open_claim("a") is None

    def test_custody_answers_for_an_unprintable_id(self, env):
        """As MCP and REST do: looked up, and shown, escaped."""
        res = _run_cli(env[1], "custody", "a", "--custody-id", BAD)
        assert res.exit_code == 0, res.output
        assert "for x<U+D800>" in res.output

    def test_a_login_name_with_no_utf8_form(self, env, monkeypatch):
        manager, cfg = env
        monkeypatch.setattr("labctl.cli._default_agent_name", lambda: BAD)
        res = _run_cli(cfg, "claim", "a", "--reason", "r")
        assert res.exit_code == 2 and "agent_name is not valid text" in res.output

    @pytest.mark.parametrize("args", [["request-release"], ["force-release", "--yes"]])
    def test_a_bad_login_name_names_no_option(self, env, monkeypatch, args):
        _, cfg = env
        _run_cli(cfg, "claim", "a", "--reason", "r")
        monkeypatch.setattr("labctl.cli._default_agent_name", lambda: BAD)
        res = _run_cli(cfg, *args, "a", "--reason", "r")
        assert res.exit_code == 1 and isinstance(res.exception, SystemExit)
        assert "your login name can't be used" in res.output
        assert "--name" not in res.output

    @pytest.mark.parametrize("args", [["request-release"], ["force-release", "--yes"]])
    def test_request_and_force_release(self, env, args):
        manager, cfg = env
        _run_cli(cfg, "claim", "a", "--reason", "r")
        res = _run_cli(cfg, *args, "a", "--reason", BAD)
        assert res.exit_code == 2, res.output
        assert isinstance(res.exception, SystemExit)
        assert "'--reason'" in res.output and "surrogate" in res.output
        assert manager.get_active_claim("a") is not None

    def test_non_ascii_accepted(self, env):
        manager, cfg = env
        res = _run_cli(cfg, "claim", "a", "--reason", "prüfen 🔧", "--name", "ü")
        assert res.exit_code == 0, res.output
        claim = manager.get_active_claim("a")
        assert (claim.reason, claim.agent_name) == ("prüfen 🔧", "ü")


class TestClaimTextRest:
    @pytest.mark.parametrize(
        "body,error,field",
        [
            ({"reason": BAD}, "invalid_claim_text", "reason"),
            ({"agent_name": BAD}, "invalid_claim_text", "agent_name"),
            ({"custody_id": BAD}, "invalid_custody_id", None),
        ],
    )
    def test_claim_refused(self, env, body, error, field):
        manager, cfg = env
        resp = _post(_rest_client(cfg), "/api/claims/a", body)
        assert resp.status_code == 400
        out = resp.get_json()
        assert out["error"] == error and out.get("field") == field
        assert next(iter(body)) in out["message"]
        assert manager.get_open_claim("a") is None

    @pytest.mark.parametrize("route", ["request-release", "force-release"])
    def test_request_and_force_release(self, env, route):
        manager, cfg = env
        client = _rest_client(cfg)
        assert _post(client, "/api/claims/a", {}).status_code == 201
        resp = _post(client, f"/api/claims/a/{route}", {"reason": BAD})
        assert resp.status_code == 400
        out = resp.get_json()
        assert (out["error"], out["field"]) == ("invalid_claim_text", "reason")
        assert manager.get_active_claim("a") is not None

    def test_non_ascii_accepted(self, env):
        manager, cfg = env
        body = {"reason": "prüfen 🔧", "agent_name": "ü"}
        assert _post(_rest_client(cfg), "/api/claims/a", body).status_code == 201
        claim = manager.get_active_claim("a")
        assert (claim.reason, claim.agent_name) == ("prüfen 🔧", "ü")
