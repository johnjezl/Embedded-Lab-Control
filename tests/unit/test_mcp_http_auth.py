"""MCP HTTP transport security (D012 WS4): API-key bearer auth, refusing
unauthenticated non-loopback binds, and Host/Origin header checks."""

import json
import os
import socket
import threading
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from unittest.mock import patch

import pytest

from labctl.core.config import AuthConfig, Config, UserConfig


@pytest.fixture(autouse=True)
def _restore_config_env(monkeypatch):
    """`labctl -c FILE mcp` writes LABCTL_CONFIG(_*)
    straight into os.environ; register them so monkeypatch restores them,
    or later tests' load_config() would be pinned to a deleted temp file."""
    for name in ("LABCTL_CONFIG", "LABCTL_CONFIG_EXCLUSIVE"):
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)


ALICE_KEY = "alice-key-0123456789abcdef"
BOB_KEY = "bob-key-0123456789abcdefgh"
AUTH_YAML = (
    "auth:\n  enabled: true\n  users:\n"
    f"    - username: alice\n      api_key: {ALICE_KEY}\n"
)


def _config(enabled=True, users=None, allowed_hosts=None, allowed_origins=None):
    config = Config()
    config.auth = AuthConfig(
        enabled=enabled,
        users=(
            users
            if users is not None
            else [
                UserConfig(username="alice", api_key=ALICE_KEY),
                UserConfig(username="bob", api_key=BOB_KEY),
            ]
        ),
    )
    config.mcp.allowed_hosts = list(allowed_hosts or [])
    config.mcp.allowed_origins = list(allowed_origins or [])
    return config


class TestUserForApiKey:
    def test_matches_user(self):
        assert _config().auth.user_for_api_key(BOB_KEY).username == "bob"

    def test_wrong_and_empty_keys_never_match(self):
        auth = _config(users=[UserConfig(username="nokey", api_key="")]).auth
        assert auth.user_for_api_key("") is None
        assert auth.user_for_api_key("x") is None
        assert _config().auth.user_for_api_key(ALICE_KEY + "x") is None

    def test_non_ascii_key_does_not_raise(self):
        # hmac.compare_digest raises TypeError on non-ASCII str.
        assert _config().auth.user_for_api_key("kéy\udcff") is None

    def test_non_string_configured_key_is_skipped(self):
        auth = _config(users=[UserConfig(username="num", api_key=12345)]).auth
        assert auth.user_for_api_key("12345") is None

    @pytest.mark.parametrize("username", [1001, "", None])
    def test_user_without_usable_name_never_matches(self, username):
        """A YAML `username: 1001` loads as int (the SDK rejects it as a
        client_id); a blank one would look unauthenticated."""
        auth = _config(users=[UserConfig(username=username, api_key=ALICE_KEY)]).auth
        assert auth.user_for_api_key(ALICE_KEY) is None
        assert auth.key_users() == []

    def test_web_lookup_delegates(self):
        from labctl.web.auth import get_user_by_api_key

        assert get_user_by_api_key(_config().auth, ALICE_KEY).username == "alice"
        assert get_user_by_api_key(_config().auth, "kéy") is None


class TestConfigParsing:
    def test_allowed_hosts_and_origins(self):
        config = Config.from_dict(
            {
                "mcp": {
                    "allowed_hosts": ["lab.example.com", "lab.example.com:*"],
                    "allowed_origins": "https://lab.example.com",
                }
            }
        )
        assert config.mcp.allowed_hosts == ["lab.example.com", "lab.example.com:*"]
        assert config.mcp.allowed_origins == ["https://lab.example.com"]
        round_trip = config.to_dict()["mcp"]
        assert round_trip["allowed_hosts"] == config.mcp.allowed_hosts
        assert round_trip["allowed_origins"] == config.mcp.allowed_origins

    def test_defaults_empty(self):
        config = Config.from_dict({})
        assert config.mcp.allowed_hosts == []
        assert config.mcp.allowed_origins == []


class TestIsLoopback:
    @pytest.mark.parametrize(
        "host", ["127.0.0.1", "127.0.0.2", "localhost", "::1", "[::1]"]
    )
    def test_loopback(self, host):
        from labctl.mcp_server import _is_loopback

        assert _is_loopback(host)

    @pytest.mark.parametrize(
        "host", ["0.0.0.0", "::", "192.168.1.5", "lab.example.com", "localhost.evil"]
    )
    def test_not_loopback(self, host):
        from labctl.mcp_server import _is_loopback

        assert not _is_loopback(host)


class TestHttpAuthPolicy:
    def test_auth_enabled_requires_keys(self):
        from labctl.mcp_server import _http_auth_required

        assert _http_auth_required("0.0.0.0", _config()) is True
        assert _http_auth_required("127.0.0.1", _config()) is True

    def test_loopback_without_auth_is_allowed(self):
        from labctl.mcp_server import _http_auth_required

        assert _http_auth_required("127.0.0.1", _config(enabled=False)) is False

    @pytest.mark.parametrize("host", ["0.0.0.0", "::", "192.168.1.5", "lab"])
    def test_non_loopback_without_auth_refused(self, host):
        from labctl.mcp_server import McpStartupError, _http_auth_required

        with pytest.raises(McpStartupError, match="without authentication"):
            _http_auth_required(host, _config(enabled=False))

    def test_auth_enabled_without_any_key_refused(self):
        from labctl.mcp_server import McpStartupError, _http_auth_required

        config = _config(users=[UserConfig(username="web-only", password_hash="h")])
        with pytest.raises(McpStartupError, match="no user in auth.users has a usable"):
            _http_auth_required("127.0.0.1", config)

    @pytest.mark.parametrize(
        "hosts,origins",
        [
            (["lab.example.com"], []),
            (["lab.example.com:*"], []),
            (["10.0.0.5:8080"], []),
            ([], ["https://lab.example.com"]),
        ],
    )
    def test_proxy_names_without_auth_refused(self, hosts, origins):
        """Loopback bind, but accepting a public name means a proxy can
        expose it: refuse without auth."""
        from labctl.mcp_server import McpStartupError, _http_auth_required

        config = _config(enabled=False, allowed_hosts=hosts, allowed_origins=origins)
        with pytest.raises(McpStartupError, match="would expose"):
            _http_auth_required("127.0.0.1", config)

    def test_loopback_names_without_auth_allowed(self):
        from labctl.mcp_server import _http_auth_required

        config = _config(
            enabled=False,
            allowed_hosts=["localhost:*", "127.0.0.1:8080", "[::1]:*"],
            allowed_origins=["http://localhost:3000"],
        )
        assert _http_auth_required("127.0.0.1", config) is False

    def test_proxy_names_with_auth_allowed(self):
        from labctl.mcp_server import _http_auth_required

        assert _http_auth_required("127.0.0.1", _config(allowed_hosts=["lab"])) is True

    def test_only_unusable_usernames_refused(self, caplog):
        from labctl.mcp_server import McpStartupError, _http_auth_required

        config = _config(users=[UserConfig(username=1001, api_key=ALICE_KEY)])
        with pytest.raises(McpStartupError, match="no user in auth.users has a usable"):
            _http_auth_required("127.0.0.1", config)
        assert "auth.users[0] ignored" in caplog.text
        assert "username is missing or not a string" in caplog.text
        assert "api_key is not a string" not in caplog.text

    def test_numeric_api_key_blamed_correctly(self, caplog):
        from labctl.mcp_server import McpStartupError, _http_auth_required

        config = _config(users=[UserConfig(username="alice", api_key=1234567890)])
        with pytest.raises(McpStartupError):
            _http_auth_required("127.0.0.1", config)
        assert "api_key is not a string" in caplog.text
        assert "username is missing" not in caplog.text

    def test_short_key_warns(self, caplog):
        from labctl.mcp_server import _http_auth_required

        config = _config(users=[UserConfig(username="weak", api_key="short")])
        assert _http_auth_required("127.0.0.1", config) is True
        assert "shorter than" in caplog.text


class TestTransportSecurity:
    def test_loopback_defaults(self):
        from labctl.mcp_server import _transport_security

        s = _transport_security("127.0.0.1", _config().mcp)
        assert s.enable_dns_rebinding_protection
        assert "127.0.0.1:*" in s.allowed_hosts
        assert "localhost:*" in s.allowed_hosts
        assert "[::1]:*" in s.allowed_hosts

    def test_other_loopback_bind_is_accepted(self):
        from labctl.mcp_server import _transport_security

        assert (
            "127.0.0.2:*"
            in _transport_security("127.0.0.2", _config().mcp).allowed_hosts
        )

    def test_configured_hosts_extend_loopback(self):
        from labctl.mcp_server import _transport_security

        mcp_cfg = _config(
            allowed_hosts=["lab.example.com"],
            allowed_origins=["https://lab.example.com"],
        ).mcp
        s = _transport_security("127.0.0.1", mcp_cfg)
        assert "lab.example.com" in s.allowed_hosts
        assert "127.0.0.1:*" in s.allowed_hosts
        assert "https://lab.example.com" in s.allowed_origins

    def test_non_loopback_with_hosts(self):
        from labctl.mcp_server import _transport_security

        s = _transport_security("0.0.0.0", _config(allowed_hosts=["lab:*"]).mcp)
        assert s.enable_dns_rebinding_protection
        assert s.allowed_hosts == ["lab:*"]

    def test_non_loopback_without_hosts_warns(self, caplog):
        from labctl.mcp_server import _transport_security

        assert _transport_security("0.0.0.0", _config().mcp) is None
        assert "allowed_hosts is not set" in caplog.text
        assert "allowed_origins is ignored" not in caplog.text

    def test_non_loopback_origins_without_hosts_warns_ignored(self, caplog):
        from labctl.mcp_server import _transport_security

        mcp_cfg = _config(allowed_origins=["https://lab.example.com"]).mcp
        assert _transport_security("0.0.0.0", mcp_cfg) is None
        assert "allowed_origins is ignored without allowed_hosts" in caplog.text


class TestRunServerRefuses:
    def test_refuses_before_starting_anything(self):
        from labctl import mcp_server

        with (
            patch.object(
                mcp_server, "_get_config", return_value=_config(enabled=False)
            ),
            patch.object(mcp_server, "_start_expiry_thread") as expiry,
            patch.object(mcp_server, "_serve_http") as run,
        ):
            with pytest.raises(mcp_server.McpStartupError):
                mcp_server.run_server(transport="http", host="0.0.0.0")
        expiry.assert_not_called()
        run.assert_not_called()

    def test_cli_reports_refusal(self, tmp_path):
        from click.testing import CliRunner

        from labctl.cli import main

        cfg = tmp_path / "c.yaml"
        cfg.write_text(f"database_path: {tmp_path / 'x.db'}\n")
        with patch("labctl.mcp_server._serve_http") as run:
            result = CliRunner().invoke(
                main, ["-c", str(cfg), "mcp", "--http", "8080", "--host", "0.0.0.0"]
            )
        assert result.exit_code != 0
        assert "without authentication" in result.output
        run.assert_not_called()

    @pytest.mark.parametrize(
        "body,args,expected,code",
        [
            ("", ["--http", "8080"], "auth: none", 0),
            (
                "auth:\n  enabled: true\n  users:\n"
                f"    - username: a\n      api_key: {ALICE_KEY}\n",
                ["--http", "8080", "--host", "0.0.0.0"],
                "auth: required",
                0,
            ),
            ("", ["--http", "8080", "--host", "0.0.0.0"], "refused: Refusing", 1),
            ("", [], "auth: n/a", 0),
            ("auth: [unclosed\n", ["--http", "8080"], "config not loaded (as user", 1),
            ("auth: [unclosed\n", [], "config not loaded (as user", 1),
            # A parse error explains the refusal it causes: reported first.
            (
                "auth: [unclosed\n",
                ["--http", "8080", "--host", "0.0.0.0"],
                "config not loaded (as user",
                1,
            ),
        ],
    )
    def test_cli_check(self, tmp_path, body, args, expected, code):
        """`labctl mcp --check` reports the startup outcome, never serves."""
        from click.testing import CliRunner

        from labctl.cli import main

        cfg = tmp_path / "c.yaml"
        cfg.write_text(f"database_path: {tmp_path / 'x.db'}\n{body}")
        with patch("labctl.mcp_server._serve_http") as run:
            result = CliRunner().invoke(main, ["-c", str(cfg), "mcp", *args, "--check"])
        assert result.exit_code == code, result.output
        assert expected in result.output
        run.assert_not_called()

    def test_cli_check_warnings_survive_quiet_log_level(self, tmp_path, caplog):
        """--check exists to show startup warnings: a config log_level of
        ERROR must not hide them."""
        import logging

        from click.testing import CliRunner

        from labctl.cli import main

        cfg = tmp_path / "c.yaml"
        cfg.write_text(
            f"database_path: {tmp_path / 'x.db'}\nlog_level: ERROR\n"
            "mcp:\n  confirm_exempt: [serial_sen]\n"
        )
        root = logging.getLogger()
        saved = root.level
        root.setLevel(logging.ERROR)
        try:
            result = CliRunner().invoke(
                main, ["-c", str(cfg), "mcp", "--http", "8080", "--check"]
            )
        finally:
            root.setLevel(saved)
        assert result.exit_code == 0, result.output
        assert "unknown tool name(s), ignored: serial_sen" in caplog.text

    def test_server_startup_warnings_survive_quiet_log_level(self, caplog):
        """The service journal gets startup warnings even with log_level:
        ERROR (only --check lowered the level before)."""
        import logging

        from labctl import mcp_server

        config = _config(enabled=False)
        config.mcp.confirm_exempt = ["serial_sen"]
        root = logging.getLogger()
        saved = root.level
        root.setLevel(logging.ERROR)
        try:
            mcp_server.check_http_startup("127.0.0.1", config)
            assert root.level == logging.ERROR  # restored
        finally:
            root.setLevel(saved)
        assert "serial_sen" in caplog.text
        # The no-auth warning too (it used to bypass the forced level).
        assert "without authentication (auth.enabled is false)" in caplog.text

    @pytest.mark.parametrize(
        "error,hint",
        [
            ("/etc/labctl/config.yaml: [Errno 13] Permission denied", True),
            ("/etc/labctl/config.yaml: while parsing a flow sequence", False),
        ],
    )
    def test_cli_check_user_hint_only_for_permission_errors(
        self, tmp_path, error, hint
    ):
        """'Run this as the service user' only helps when access is the
        problem, not for a broken file."""
        from click.testing import CliRunner

        from labctl.cli import main

        cfg = tmp_path / "c.yaml"
        cfg.write_text(f"database_path: {tmp_path / 'x.db'}\n")
        broken = _config()
        broken.load_errors = [error]
        broken.load_denied = hint
        with patch("labctl.mcp_server._get_config", return_value=broken):
            result = CliRunner().invoke(
                main, ["-c", str(cfg), "mcp", "--http", "8080", "--check"]
            )
        assert result.exit_code == 1
        assert ("sudo -u labctl" in result.output) is hint

    def test_http_refuses_when_config_not_loaded(self):
        """Fail closed: a broken or unreadable config would otherwise mean
        serving on defaults, i.e. without the auth it enables."""
        from labctl import mcp_server

        config = _config()  # auth on: what the intended file said
        config.load_errors = ["/etc/labctl/config.yaml: while parsing ..."]
        with pytest.raises(mcp_server.McpStartupError, match="config not loaded"):
            mcp_server.check_http_startup("127.0.0.1", config)

    def test_stdio_starts_despite_load_errors(self, caplog):
        from labctl import mcp_server

        config = _config()
        config.load_errors = ["/home/u/.config/labctl/config.yaml: bad"]
        mcp_server.check_stdio_startup(config)
        assert "Config file not loaded, ignored" in caplog.text

    def test_host_requires_http(self, tmp_path):
        """`--host` without `--http` used to be ignored (and --check said
        "auth: n/a", exit 0)."""
        from click.testing import CliRunner

        from labctl.cli import main

        cfg = tmp_path / "c.yaml"
        cfg.write_text(f"database_path: {tmp_path / 'x.db'}\n")
        result = CliRunner().invoke(
            main, ["-c", str(cfg), "mcp", "--host", "0.0.0.0", "--check"]
        )
        assert result.exit_code == 2
        assert "--host only applies with --http" in result.output

    def test_check_warns_unknown_confirm_exemption(self, caplog):
        """--check runs the same startup warnings as the server."""
        from labctl import mcp_server

        config = _config(enabled=False)
        config.mcp.confirm_exempt = ["serial_sen"]
        required, _ = mcp_server.check_http_startup("127.0.0.1", config)
        assert required is False
        assert "unknown tool name(s), ignored: serial_sen" in caplog.text

    def test_run_server_uses_check_http_startup(self, http_auth_restore):
        """One copy of the startup checks: run_server calls the same function
        `--check` does, so the two can't drift."""
        from labctl import mcp_server

        config = _config()
        with (
            patch.object(mcp_server, "_get_config", return_value=config),
            patch.object(
                mcp_server,
                "check_http_startup",
                side_effect=mcp_server.McpStartupError("nope"),
            ) as check,
            patch.object(mcp_server, "_serve_http") as run,
        ):
            with pytest.raises(mcp_server.McpStartupError):
                mcp_server.run_server(transport="http", host="127.0.0.1")
        check.assert_called_once_with("127.0.0.1", config, None)
        run.assert_not_called()

    def test_run_server_uses_check_stdio_startup(self):
        from labctl import mcp_server

        config = _config()
        with (
            patch.object(mcp_server, "_get_config", return_value=config),
            patch.object(mcp_server, "check_stdio_startup") as check,
            patch.object(mcp_server, "_start_expiry_thread"),
            patch("atexit.register"),
            patch.object(mcp_server.mcp, "run"),
        ):
            mcp_server.run_server(transport="stdio")
        check.assert_called_once_with(config)

    def test_passes_security_and_enables_auth(self, http_auth_restore, capsys):
        from labctl import mcp_server

        with (
            patch.object(mcp_server, "_get_config", return_value=_config()),
            patch.object(mcp_server, "_start_expiry_thread"),
            patch("atexit.register"),
            patch.object(mcp_server, "_serve_http") as run,
        ):
            mcp_server.run_server(transport="http", host="127.0.0.1", http_port=9)
        # The service journal shows the auth mode, whatever log_level says.
        assert "MCP HTTP: API keys required" in capsys.readouterr().out
        security = run.call_args.args[2]
        assert security.enable_dns_rebinding_protection
        assert mcp_server._http_security is security  # the upload route's too
        assert isinstance(mcp_server.mcp._token_verifier, mcp_server._ApiKeyVerifier)


class TestConfigLoadErrors:
    def test_inaccessible_explicit_config_warns(self, tmp_path, caplog):
        """`-c FILE` the user can't reach: a warning, not a silent run on
        defaults (search-path entries only log at debug)."""
        import logging
        import os

        from labctl.core.config import load_config

        if os.geteuid() == 0:
            pytest.skip("root can stat anything")
        locked = tmp_path / "locked"
        locked.mkdir()
        locked.chmod(0o000)
        try:
            with caplog.at_level(logging.DEBUG, logger="labctl.core.config"):
                load_config(locked / "config.yaml")
        finally:
            locked.chmod(0o755)
        records = [r for r in caplog.records if "Failed to access" in r.message]
        assert records and records[0].levelno == logging.WARNING

    def test_inaccessible_named_config_warns_even_if_not_exclusive(
        self, tmp_path, monkeypatch, caplog
    ):
        import logging
        import os

        from labctl.core import config as config_mod

        if os.geteuid() == 0:
            pytest.skip("root can stat anything")
        locked = tmp_path / "locked"
        locked.mkdir()
        locked.chmod(0o000)
        monkeypatch.setenv("LABCTL_CONFIG", str(locked / "config.yaml"))
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
        monkeypatch.setattr(config_mod, "SYSTEM_CONFIG_FILE", tmp_path / "none.yaml")
        try:
            with caplog.at_level(logging.DEBUG, logger="labctl.core.config"):
                config_mod.load_config()
        finally:
            locked.chmod(0o755)
        records = [r for r in caplog.records if "Failed to access" in r.message]
        assert records and records[0].levelno == logging.WARNING

    def test_inaccessible_config_recorded(self, tmp_path):
        """A config the user can't even stat (750 directory) is a load
        error, not "no config": --check must not report built-in defaults
        as if nothing were there."""
        import os

        from labctl.core.config import load_config

        if os.geteuid() == 0:
            pytest.skip("root can stat anything")
        locked = tmp_path / "locked"
        locked.mkdir()
        (locked / "config.yaml").write_text("auth:\n  enabled: true\n")
        locked.chmod(0o000)
        try:
            config = load_config(locked / "config.yaml")
        finally:
            locked.chmod(0o755)
        assert config.source_path is None
        assert len(config.load_errors) == 1
        assert "Permission denied" in config.load_errors[0]


class TestConfigSymlinkLoop:
    def test_looping_search_path_entry_skipped(self, tmp_path, monkeypatch):
        """A dotfile manager's looping symlink is skipped as before (like
        Path.exists()), not a load error that fails --check."""
        from labctl.core import config as config_mod

        xdg = tmp_path / "xdg"
        (xdg / "labctl").mkdir(parents=True)
        loop = xdg / "labctl" / "config.yaml"
        loop.symlink_to(loop)
        system = tmp_path / "system.yaml"
        system.write_text("log_level: INFO\n")
        monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
        monkeypatch.setattr(config_mod, "SYSTEM_CONFIG_FILE", system)
        config = config_mod.load_config()
        assert config.load_errors == []
        assert config.source_path == system


class TestCliFailsClosedOnBrokenConfig:
    """A config that doesn't load used to crash (invalid values) or fall
    back to defaults (YAML errors): never serve on defaults instead."""

    @pytest.mark.parametrize(
        "body", ["auth: [unclosed\n", "database:\n  timeout_seconds: 10s\n"]
    )
    def test_named_config_broken_fails_command(self, tmp_path, body):
        from click.testing import CliRunner

        from labctl.cli import main

        cfg = tmp_path / "c.yaml"
        cfg.write_text(f"auth:\n  enabled: true\n{body}")
        result = CliRunner().invoke(main, ["-c", str(cfg), "list"])
        assert result.exit_code == 1
        assert "config not loaded" in result.output

    def test_labctl_config_env_broken_fails_command(self, tmp_path, monkeypatch):
        from click.testing import CliRunner

        from labctl.cli import main

        cfg = tmp_path / "c.yaml"
        cfg.write_text("database:\n  timeout_seconds: 10s\n")
        monkeypatch.setenv("LABCTL_CONFIG", str(cfg))
        monkeypatch.setenv("LABCTL_CONFIG_EXCLUSIVE", "1")
        result = CliRunner().invoke(main, ["list"])
        assert result.exit_code == 1
        assert "config not loaded" in result.output

    @pytest.mark.parametrize(
        "args",
        [
            ["user", "generate-key"],
            ["user", "hash-password", "--help"],
            ["--help"],
            ["list", "--help"],
        ],
    )
    def test_config_free_commands_still_work(self, tmp_path, monkeypatch, args):
        """Commands that don't read the config (incl. the ones that help fix
        it) run; the check is where the config is used, not on argv."""
        from click.testing import CliRunner

        from labctl.cli import main

        cfg = tmp_path / "c.yaml"
        cfg.write_text("auth: [unclosed\n")
        monkeypatch.setenv("LABCTL_CONFIG", str(cfg))
        result = CliRunner().invoke(main, args)
        assert result.exit_code == 0, result.output

    def test_option_value_like_help_flag_does_not_bypass(self, tmp_path):
        """`-h` is network set's --hostname: it must not exempt the command."""
        from click.testing import CliRunner

        from labctl.cli import main

        cfg = tmp_path / "c.yaml"
        cfg.write_text("database:\n  timeout_seconds: 10s\n")
        result = CliRunner().invoke(
            main,
            [
                "-c",
                str(cfg),
                "network",
                "set",
                "b1",
                "ethernet",
                "10.0.0.5",
                "-h",
                "b1",
            ],
        )
        assert result.exit_code == 1, result.output
        assert "config not loaded" in result.output
        assert not (tmp_path / "labctl.db").exists()

    def test_create_app_fails_closed(self):
        """WSGI servers and other create_app() callers, not just `labctl web`."""
        from labctl.web import create_app

        broken = _config()
        broken.load_errors = ["/etc/labctl/config.yaml: while parsing"]
        with pytest.raises(RuntimeError, match="config not loaded"):
            create_app(broken)

    def test_web_refuses_on_search_path_config_error(self, tmp_path, monkeypatch):
        from click.testing import CliRunner

        from labctl.cli import main
        from labctl.core import config as config_mod

        xdg = tmp_path / "xdg"
        (xdg / "labctl").mkdir(parents=True)
        (xdg / "labctl" / "config.yaml").write_text(
            "auth:\n  enabled: true\ndatabase:\n  timeout_seconds: 10s\n"
        )
        monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
        monkeypatch.setattr(config_mod, "SYSTEM_CONFIG_FILE", tmp_path / "none.yaml")
        with patch("labctl.web.create_app") as create_app:
            result = CliRunner().invoke(main, ["web", "--port", "5999"])
        assert result.exit_code == 1
        assert "Refusing to start the web server" in result.output
        create_app.assert_not_called()


class TestExclusiveConfigMissing:
    def test_missing_exclusive_config_recorded(self, tmp_path, monkeypatch, caplog):
        """LABCTL_CONFIG + EXCLUSIVE naming a missing file means defaults:
        a load error and a warning, not a silent "no config"."""
        from labctl.core.config import load_config

        monkeypatch.setenv("LABCTL_CONFIG", str(tmp_path / "typo.yml"))
        monkeypatch.setenv("LABCTL_CONFIG_EXCLUSIVE", "1")
        config = load_config()
        assert "typo.yml not found" in caplog.text
        assert config.source_path is None
        assert config.load_errors == [
            f"{tmp_path / 'typo.yml'}: No such file or directory"
        ]

    def test_missing_search_path_entries_not_errors(self, tmp_path, monkeypatch):
        """Absent files in the normal search order are not errors."""
        from labctl.core import config as config_mod

        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
        monkeypatch.setattr(config_mod, "SYSTEM_CONFIG_FILE", tmp_path / "none.yaml")
        assert config_mod.load_config().load_errors == []


class TestConfigPinning:
    """A running server keeps its startup config; only API keys are re-read
    (from the startup file, failing closed)."""

    def test_snapshot_beats_environment_not_explicit_path(self, tmp_path, monkeypatch):
        from labctl.core import config as config_mod

        cfg = tmp_path / "c.yaml"
        cfg.write_text("auth:\n  enabled: true\n")
        config_mod.snapshot_config(config_mod.Config())
        monkeypatch.setenv("LABCTL_CONFIG", str(cfg))
        monkeypatch.setenv("LABCTL_CONFIG_EXCLUSIVE", "1")
        assert config_mod.load_config().auth.enabled is False
        assert config_mod.load_config(cfg).auth.enabled is True

    @pytest.mark.parametrize(
        "change",
        [
            "",  # truncated by an in-place save
            "mcp: [unclosed\n",
            "database:\n  timeout_seconds: 10s\n",
            "database_path: /elsewhere.db\nmcp:\n  allow_admin_actuator_ops: true\n",
        ],
        ids=["truncated", "yaml-error", "invalid-value", "valid-edit"],
    )
    def test_running_server_keeps_startup_config(self, tmp_path, change):
        """Whatever happens to the file, every load_config() caller (the
        database included) keeps the startup config until a restart."""
        from labctl.core import config as config_mod

        cfg = tmp_path / "c.yaml"
        cfg.write_text(f"database_path: {tmp_path / 'shared.db'}\n{AUTH_YAML}")
        config_mod.snapshot_config(config_mod.load_config(cfg))
        cfg.write_text(change)
        kept = config_mod.load_config()
        assert kept.database_path == tmp_path / "shared.db"
        assert kept.mcp.allow_admin_actuator_ops is False

    def test_keys_reread_from_startup_file_and_fail_closed(self, tmp_path):
        from labctl.core import config as config_mod

        cfg = tmp_path / "c.yaml"
        cfg.write_text(AUTH_YAML)
        config_mod.snapshot_config(config_mod.load_config(cfg))
        cfg.write_text("auth:\n  enabled: true\n  users: []\n")  # key revoked
        assert (
            config_mod.load_config(fresh=True).auth.user_for_api_key(ALICE_KEY) is None
        )
        cfg.write_text("auth: [unclosed\n")  # broken: no users at all
        fresh = config_mod.load_config(fresh=True)
        assert fresh.load_errors and fresh.auth.key_users() == []

    def test_fresh_reload_is_quiet_and_reported_once(self, tmp_path, caplog):
        """Per-request key re-reads (reachable without auth) don't log; the
        verifier reports the file breaking or recovering once per change."""
        import logging

        from labctl import mcp_server
        from labctl.core import config as config_mod

        cfg = tmp_path / "c.yaml"
        cfg.write_text(AUTH_YAML)
        config_mod.snapshot_config(config_mod.load_config(cfg))
        cfg.write_text("auth: [unclosed\n")
        verifier = mcp_server._ApiKeyVerifier()
        with caplog.at_level(logging.DEBUG):
            for seq in range(1, 6):
                verifier._report_config_state(mcp_server._fresh_config(), seq)
        config_msgs = [r for r in caplog.records if r.name == "labctl.core.config"]
        assert config_msgs == []
        refusals = [r for r in caplog.records if "refusing every key" in r.message]
        assert len(refusals) == 1
        cfg.write_text(AUTH_YAML)
        verifier._report_config_state(mcp_server._fresh_config(), 6)
        assert "loads again" in caplog.text

    def test_stale_overlapping_read_not_reported(self, tmp_path, caplog):
        """A slow read of a half-saved file finishing after a newer good
        read must not leave "refusing every key" as the last word."""
        from labctl import mcp_server

        verifier = mcp_server._ApiKeyVerifier()
        broken = _config()
        broken.load_errors = ["/x.yaml: while parsing"]
        verifier._report_config_state(broken, 1)  # file breaks
        verifier._report_config_state(_config(), 3)  # newer read: fixed
        caplog.clear()
        verifier._report_config_state(broken, 2)  # older read finishes late
        assert "refusing every key" not in caplog.text
        assert verifier._config_ok is True

    def test_state_change_survives_quiet_log_level(self, caplog):
        import logging

        from labctl import mcp_server

        verifier = mcp_server._ApiKeyVerifier()
        broken = _config()
        broken.load_errors = ["/x.yaml: while parsing"]
        root = logging.getLogger()
        saved = root.level
        root.setLevel(logging.ERROR)
        try:
            verifier._report_config_state(broken, 1)
        finally:
            root.setLevel(saved)
        assert "refusing every key" in caplog.text

    def test_missing_named_config_is_an_error_even_if_not_exclusive(
        self, tmp_path, monkeypatch
    ):
        """LABCTL_CONFIG naming a missing file (a typo) still falls back,
        but is recorded, so HTTP refuses to start and --check fails."""
        from labctl.core import config as config_mod

        monkeypatch.setenv("LABCTL_CONFIG", str(tmp_path / "lab.yml"))
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
        monkeypatch.setattr(config_mod, "SYSTEM_CONFIG_FILE", tmp_path / "none.yaml")
        config = config_mod.load_config()
        assert config.load_errors == [
            f"{tmp_path / 'lab.yml'}: No such file or directory"
        ]

    def test_invalid_value_falls_through_like_parse_error(self, tmp_path, monkeypatch):
        from labctl.core import config as config_mod

        xdg = tmp_path / "xdg"
        (xdg / "labctl").mkdir(parents=True)
        (xdg / "labctl" / "config.yaml").write_text(
            "database:\n  timeout_seconds: 10s\n"
        )
        system = tmp_path / "system.yaml"
        system.write_text(f"database_path: {tmp_path / 'etc.db'}\n")
        monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
        monkeypatch.setattr(config_mod, "SYSTEM_CONFIG_FILE", system)
        config = config_mod.load_config()
        assert config.source_path == system
        assert config.database_path == tmp_path / "etc.db"
        assert "invalid value" in config.load_errors[0]

    def test_started_on_defaults_stays_on_defaults(self, tmp_path, monkeypatch):
        """No config at startup: a file created later is not picked up."""
        from labctl import mcp_server
        from labctl.core import config as config_mod

        xdg = tmp_path / "xdg"
        monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
        monkeypatch.setattr(config_mod, "SYSTEM_CONFIG_FILE", tmp_path / "none.yaml")
        with (
            patch.object(mcp_server, "_start_expiry_thread"),
            patch("atexit.register"),
            patch.object(mcp_server.mcp, "run"),
        ):
            mcp_server.run_server(transport="stdio")
        (xdg / "labctl").mkdir(parents=True)
        (xdg / "labctl" / "config.yaml").write_text(
            "mcp:\n  allow_admin_actuator_ops: true\n"
        )
        config = mcp_server._get_config()
        assert config.source_path is None
        assert config.mcp.allow_admin_actuator_ops is False

    @pytest.mark.parametrize(
        "transport,kwargs",
        [("http", {"host": "127.0.0.1", "http_port": 9}), ("stdio", {})],
    )
    def test_pinned_without_auth_too(self, tmp_path, transport, kwargs):
        """No-auth HTTP and stdio snapshot their config too."""
        from labctl import mcp_server
        from labctl.core import config as config_mod

        config = _config(enabled=False)
        config.source_path = tmp_path / "mine.yaml"
        with (
            patch.object(mcp_server, "_get_config", return_value=config),
            patch.object(mcp_server, "_start_expiry_thread"),
            patch("atexit.register"),
            patch.object(mcp_server.mcp, "run"),
            patch.object(mcp_server, "_serve_http"),
        ):
            mcp_server.run_server(transport=transport, **kwargs)
        assert config_mod._snapshot is config
        # Process-local: nothing for child processes to inherit.
        assert "LABCTL_CONFIG" not in os.environ

    @pytest.fixture
    def two_configs(self, tmp_path, monkeypatch):
        """A user config (alice's key) and a stand-in system config (bob's)."""
        from labctl.core import config as config_mod

        xdg = tmp_path / "xdg"
        (xdg / "labctl").mkdir(parents=True)
        user_cfg = xdg / "labctl" / "config.yaml"
        system_cfg = tmp_path / "system.yaml"
        auth = (
            "auth:\n  enabled: true\n  users:\n"
            "    - username: {u}\n      api_key: {k}\n"
        )
        user_cfg.write_text(auth.format(u="alice", k=ALICE_KEY))
        system_cfg.write_text(auth.format(u="bob", k=BOB_KEY))
        monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
        monkeypatch.setattr(config_mod, "SYSTEM_CONFIG_FILE", system_cfg)
        return user_cfg

    def test_source_path_recorded(self, two_configs):
        from labctl.core.config import load_config

        assert load_config().source_path == two_configs

    def test_unpinned_broken_user_config_falls_back(self, two_configs):
        """The hazard: without pinning, bob's /etc key would be accepted."""
        from labctl.core.config import load_config

        two_configs.write_text("auth: [unclosed\n")
        assert load_config().auth.user_for_api_key(BOB_KEY) is not None

    def test_pinned_broken_config_fails_closed(self, two_configs):
        """The API-key check's fresh load: neither bob's /etc key nor, while
        the file is broken, alice's last-good one."""
        from labctl.core.config import load_config, snapshot_config
        from labctl.mcp_server import _fresh_config

        snapshot_config(load_config())
        two_configs.write_text("auth: [unclosed\n")
        config = _fresh_config()
        assert config.auth.user_for_api_key(BOB_KEY) is None
        assert config.auth.user_for_api_key(ALICE_KEY) is None

    def test_run_server_pins_when_auth_required(self, two_configs, http_auth_restore):
        from labctl import mcp_server

        with (
            patch.object(mcp_server, "_start_expiry_thread"),
            patch("atexit.register"),
            patch.object(mcp_server, "_serve_http"),
        ):
            mcp_server.run_server(transport="http", host="127.0.0.1", http_port=9)
        from labctl.core import config as config_mod

        assert config_mod._snapshot.source_path == two_configs


# ---------------------------------------------------------------------------
# Real HTTP requests against the SDK app: pins how _enable_http_auth plugs
# into the SDK (it sets attributes the SDK reads when building the app).
# ---------------------------------------------------------------------------


@pytest.fixture
def http_auth_restore():
    from labctl import mcp_server

    saved = (mcp_server.mcp.settings.auth, mcp_server.mcp._token_verifier)
    yield
    mcp_server.mcp.settings.auth, mcp_server.mcp._token_verifier = saved


@pytest.fixture
def whoami_tool():
    """A throwaway tool reporting the audit actor its call runs under."""
    from labctl import mcp_server
    from labctl.core import audit

    @mcp_server._with_mcp_activity
    def whoami() -> str:
        return audit.current_actor()

    mcp_server.mcp.add_tool(whoami, name="test_whoami")
    yield
    mcp_server.mcp.remove_tool("test_whoami")


@contextmanager
def _serving(config):
    """Serve the MCP app on an ephemeral loopback port with auth enabled
    (``config``'s users); yields its URL."""
    import uvicorn

    from labctl import mcp_server

    with patch.object(mcp_server, "_fresh_config", return_value=config):
        mcp_server._enable_http_auth()
        app = mcp_server.mcp.streamable_http_app(
            transport_security=mcp_server._transport_security("127.0.0.1", config.mcp)
        )
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        server = uvicorn.Server(
            uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
        )
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        deadline = time.monotonic() + 10
        while not server.started:
            assert time.monotonic() < deadline, "MCP HTTP server did not start"
            time.sleep(0.02)
        try:
            yield f"http://127.0.0.1:{port}/mcp"
        finally:
            server.should_exit = True
            thread.join(timeout=10)


@pytest.fixture
def live_server(http_auth_restore, whoami_tool):
    """Serve the MCP app on an ephemeral loopback port with auth enabled."""
    with _serving(_config(allowed_hosts=["lab.example.com"])) as url:
        yield url


INIT = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "1"},
    },
}


def _post(url, body, token=None, session=None, host=None):
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": "2025-06-18",
    }
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    if session:
        headers["Mcp-Session-Id"] = session
    if host:
        headers["Host"] = host
    request = urllib.request.Request(
        url, data=json.dumps(body).encode(), headers=headers
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as resp:
            return resp.status, resp.headers, resp.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.headers, e.read().decode()


def _open_session(url, token):
    status, headers, _ = _post(url, INIT, token)
    assert status == 200
    session = headers["Mcp-Session-Id"]
    notified = {"jsonrpc": "2.0", "method": "notifications/initialized"}
    assert _post(url, notified, token, session)[0] == 202
    return session


CALL_WHOAMI = {
    "jsonrpc": "2.0",
    "id": 2,
    "method": "tools/call",
    "params": {"name": "test_whoami", "arguments": {}},
}


class TestLiveHttpAuth:
    def test_missing_token_rejected(self, live_server):
        status, headers, _ = _post(live_server, INIT)
        assert status == 401
        assert headers["WWW-Authenticate"].startswith("Bearer")

    @pytest.mark.parametrize("token", ["wrong", "", ALICE_KEY[:-1], "kéy"])
    def test_bad_token_rejected(self, live_server, token):
        assert _post(live_server, INIT, token)[0] == 401

    def test_valid_key_attributes_audit_to_user(self, live_server):
        session = _open_session(live_server, ALICE_KEY)
        status, _, body = _post(live_server, CALL_WHOAMI, ALICE_KEY, session)
        assert status == 200
        assert ":alice" in body

    def test_session_bound_to_its_user(self, live_server):
        session = _open_session(live_server, ALICE_KEY)
        status, _, body = _post(live_server, CALL_WHOAMI, BOB_KEY, session)
        assert status in (403, 404)
        assert ":alice" not in body

    def test_revoked_key_rejected_without_restart(self, live_server):
        from labctl import mcp_server

        session = _open_session(live_server, ALICE_KEY)
        revoked = _config(users=[UserConfig(username="bob", api_key=BOB_KEY)])
        with patch.object(mcp_server, "_fresh_config", return_value=revoked):
            assert _post(live_server, CALL_WHOAMI, ALICE_KEY, session)[0] == 401

    def test_unknown_host_header_rejected(self, live_server):
        assert _post(live_server, INIT, ALICE_KEY, host="evil.example:80")[0] == 421

    def test_configured_host_header_accepted(self, live_server):
        assert _post(live_server, INIT, ALICE_KEY, host="lab.example.com")[0] == 200


# ---------------------------------------------------------------------------
# Device custody over real HTTP (#85): two MCP sessions under one API key
# are one claimant (D015) but two custody holders.
# ---------------------------------------------------------------------------


@pytest.fixture
def custody_server(http_auth_restore, tmp_path):
    """The MCP app over HTTP (transport ``http``), auth on, claims on, a
    throwaway lab with board ``pi``. Yields (url, manager)."""
    from labctl import mcp_server
    from labctl.core.database import get_database
    from labctl.core.manager import ResourceManager

    manager = ResourceManager(get_database(tmp_path / "lab.db"))
    manager.create_sbc(name="pi")
    config = _config()
    config.database_path = tmp_path / "lab.db"
    saved = (mcp_server._SESSION_ID, mcp_server._SESSION_KIND)
    mcp_server._set_transport("http")
    try:
        with (
            patch.object(mcp_server, "_get_manager", return_value=manager),
            patch.object(mcp_server, "_get_config", return_value=config),
            patch.dict(mcp_server._USER_AGENT_NAMES, clear=True),
            _serving(config) as url,
        ):
            yield url, manager
    finally:
        mcp_server._SESSION_ID, mcp_server._SESSION_KIND = saved


def _rpc_result(body: str) -> dict:
    """The JSON-RPC result of a response, sent as JSON or as an SSE
    stream."""
    if body.lstrip().startswith("{"):
        return json.loads(body)["result"]
    for line in body.splitlines():
        if line.startswith("data:"):
            message = json.loads(line[len("data:") :])
            if "result" in message or "error" in message:
                return message["result"]
    raise AssertionError(f"no JSON-RPC result in {body!r}")


def _raw_call(url, token, session, tool, **arguments):
    """Call ``tool`` in MCP session ``session``: (HTTP status, body)."""
    status, _, body = _post(
        url,
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        },
        token,
        session,
    )
    return status, body


def _digest(transport_session: str) -> str:
    """The HTTP custody ID's stand-in for a transport session."""
    import hashlib

    return hashlib.sha256(transport_session.encode()).hexdigest()[:16]


def _call(url, token, session, tool, **arguments) -> dict:
    """Call ``tool`` in MCP session ``session``; its JSON result."""
    status, body = _raw_call(url, token, session, tool, **arguments)
    assert status == 200, body
    result = _rpc_result(body)
    assert not result.get("isError"), result
    return json.loads(result["content"][0]["text"])


class TestLiveHttpCustody:
    """Custody over real HTTP: holders and identities across sessions and
    reconnects, explicit ids, claim enforcement (unchanged), errors, a
    client-sent ctx, the session header, the session's end."""

    def test_two_sessions_one_key_are_two_custody_holders(self, custody_server):
        from labctl import mcp_server

        url, manager = custody_server
        session_a = _open_session(url, ALICE_KEY)
        session_b = _open_session(url, ALICE_KEY)
        assert session_a != session_b
        claim_session = f"{mcp_server._SESSION_ID}:alice"
        assert claim_session.startswith("mcp-http:")

        claimed = _call(
            url, ALICE_KEY, session_a, "claim_sbc", sbc_name="pi", agent_name="a"
        )
        assert claimed["status"] == "claimed"
        claim_a = manager.get_active_claim("pi")
        assert claim_a.session_id == claim_session
        assert claim_a.custody_id == f"{claim_session}#{_digest(session_a)}"
        assert claimed["claim"]["custody_id"] == claim_a.custody_id

        released = _call(
            url,
            ALICE_KEY,
            session_a,
            "release_sbc",
            sbc_name="pi",
            summary="updated U-Boot",
            functional="yes",
            fingerprint={"u-boot": "2024.04"},
        )
        assert released["statement"]["summary"] == "updated U-Boot"

        claimed_b = _call(
            url, ALICE_KEY, session_b, "claim_sbc", sbc_name="pi", agent_name="b"
        )
        assert claimed_b["status"] == "claimed"
        claim_b = manager.get_active_claim("pi")
        # One claimant (the same claim session and owner), two holders.
        assert claim_b.session_id == claim_session
        assert claim_b.owner == "alice"
        assert claim_b.custody_id == f"{claim_session}#{_digest(session_b)}"
        custody = claimed_b["custody"]
        assert custody["activity_since_your_release"] is True
        [holder] = custody["holders_since"]
        assert holder["agent_name"] == "a"
        assert holder["statement"]["summary"] == "updated U-Boot"
        assert custody["last_fingerprint"] == {"u-boot": "2024.04"}

        # get_custody defaults to the calling session's identity too.
        full_b = _call(url, ALICE_KEY, session_b, "get_custody", sbc_name="pi")
        assert full_b["holders_since"][0]["custody_id"] == claim_a.custody_id
        full_a = _call(url, ALICE_KEY, session_a, "get_custody", sbc_name="pi")
        assert [h["custody_id"] for h in full_a["holders_since"]] == [
            claim_b.custody_id
        ]

    def test_claim_enforcement_still_sees_one_owner(self, custody_server):
        """Session A may act on, re-claim and release session B's claim:
        the same user (D015). Custody identity changes none of that."""
        url, manager = custody_server
        session_a = _open_session(url, ALICE_KEY)
        session_b = _open_session(url, ALICE_KEY)
        _call(url, ALICE_KEY, session_b, "claim_sbc", sbc_name="pi", agent_name="b")
        custody_b = manager.get_active_claim("pi").custody_id

        again = _call(url, ALICE_KEY, session_a, "claim_sbc", sbc_name="pi")
        assert again["status"] == "already_claimed"
        assert again["claim"]["custody_id"] == custody_b
        assert "note" not in again  # no custody_id was asked for

        released = _call(url, ALICE_KEY, session_a, "release_sbc", sbc_name="pi")
        assert released["status"] == "released"
        assert manager.get_active_claim("pi") is None

    def test_other_user_is_refused_as_before(self, custody_server):
        url, manager = custody_server
        session_a = _open_session(url, ALICE_KEY)
        session_bob = _open_session(url, BOB_KEY)
        _call(url, ALICE_KEY, session_a, "claim_sbc", sbc_name="pi", agent_name="a")
        refused = _call(url, BOB_KEY, session_bob, "claim_sbc", sbc_name="pi")
        assert refused["error"] == "sbc_claimed"

    def test_reconnect_sees_own_earlier_work_as_activity(self, custody_server):
        url, manager = custody_server
        a = _open_session(url, ALICE_KEY)
        _call(url, ALICE_KEY, a, "claim_sbc", sbc_name="pi", agent_name="a")
        _call(url, ALICE_KEY, a, "release_sbc", sbc_name="pi", summary="x")
        # Same session reclaims: no activity.
        same = _call(url, ALICE_KEY, a, "claim_sbc", sbc_name="pi", agent_name="a")
        assert same["custody"]["activity_since_your_release"] is False
        # Small, even with the long HTTP default custody_id.
        assert len(json.dumps(same["custody"])) < 200
        _call(url, ALICE_KEY, a, "release_sbc", sbc_name="pi")
        a2 = _open_session(url, ALICE_KEY)
        again = _call(url, ALICE_KEY, a2, "claim_sbc", sbc_name="pi", agent_name="a")
        assert again["custody"]["activity_since_your_release"] is True
        assert again["custody"]["baseline"] is None

    def test_explicit_custody_id_carried_across_sessions(self, custody_server):
        url, manager = custody_server
        a = _open_session(url, ALICE_KEY)
        _call(
            url,
            ALICE_KEY,
            a,
            "claim_sbc",
            sbc_name="pi",
            agent_name="a",
            custody_id="task-42",
        )
        _call(url, ALICE_KEY, a, "release_sbc", sbc_name="pi", functional="yes")
        a2 = _open_session(url, ALICE_KEY)
        again = _call(
            url,
            ALICE_KEY,
            a2,
            "claim_sbc",
            sbc_name="pi",
            agent_name="a",
            custody_id="task-42",
        )
        assert again["custody"]["activity_since_your_release"] is False
        assert len(json.dumps(again["custody"])) < 200
        # get_custody with the same explicit id from yet another session.
        a3 = _open_session(url, BOB_KEY)
        full = _call(
            url, BOB_KEY, a3, "get_custody", sbc_name="pi", custody_id="task-42"
        )
        assert full["activity_since_your_release"] is False

    def test_invalid_custody_id_over_http_claims_nothing(self, custody_server):
        url, manager = custody_server
        a = _open_session(url, ALICE_KEY)
        r = _call(url, ALICE_KEY, a, "claim_sbc", sbc_name="pi", custody_id="x" * 129)
        assert r["error"] == "invalid_custody_id"
        assert manager.get_active_claim("pi") is None

    def test_invalid_statement_over_http_releases_nothing(self, custody_server):
        url, manager = custody_server
        a = _open_session(url, ALICE_KEY)
        _call(url, ALICE_KEY, a, "claim_sbc", sbc_name="pi", agent_name="a")
        r = _call(url, ALICE_KEY, a, "release_sbc", sbc_name="pi", fingerprint={"k": 1})
        assert r["error"] == "invalid_release_statement"
        assert manager.get_active_claim("pi") is not None

    def test_client_cannot_inject_ctx_argument(self, custody_server):
        """A client passing 'ctx' must not override the injected Context."""
        url, manager = custody_server
        a = _open_session(url, ALICE_KEY)
        status, body = _raw_call(
            url,
            ALICE_KEY,
            a,
            "claim_sbc",
            sbc_name="pi",
            agent_name="a",
            ctx="evil",
        )
        assert status == 200, body
        claim = manager.get_active_claim("pi")
        assert claim is not None
        assert claim.custody_id.endswith(f"#{_digest(a)}")

    def test_tool_call_without_session_header_refused(self, custody_server):
        url, manager = custody_server
        _open_session(url, ALICE_KEY)
        status, body = _raw_call(url, ALICE_KEY, None, "claim_sbc", sbc_name="pi")
        assert status >= 400
        assert manager.get_active_claim("pi") is None

    def test_get_custody_errors_over_http(self, custody_server):
        url, manager = custody_server
        a = _open_session(url, ALICE_KEY)
        assert _call(url, ALICE_KEY, a, "get_custody", sbc_name="nope")["error"] == (
            "unknown_sbc"
        )
        assert (
            _call(url, ALICE_KEY, a, "get_custody", sbc_name="pi", since="yesterday")[
                "error"
            ]
            == "invalid_since"
        )

    def test_audit_actor_is_session_not_custody_id(self, custody_server):
        url, manager = custody_server
        a = _open_session(url, ALICE_KEY)
        _call(
            url,
            ALICE_KEY,
            a,
            "claim_sbc",
            sbc_name="pi",
            agent_name="a",
            custody_id="task-zz",
        )
        rows = manager.db.execute("SELECT actor FROM audit_log WHERE action = 'claim'")
        actors = [r["actor"] for r in rows]
        assert actors and all("task-zz" not in x for x in actors)
        assert all(x.startswith("mcp-http:") for x in actors)

    def test_other_session_reclaim_reports_callers_custody(self, custody_server):
        """A released; B (same key) claimed, released and claimed again.
        A's claim_sbc is already_claimed (one owner), but the custody block
        is A's: B's claims are activity since A's release."""
        url, manager = custody_server
        a = _open_session(url, ALICE_KEY)
        b = _open_session(url, ALICE_KEY)
        _call(url, ALICE_KEY, a, "claim_sbc", sbc_name="pi", agent_name="a")
        custody_a = manager.get_active_claim("pi").custody_id
        _call(url, ALICE_KEY, a, "release_sbc", sbc_name="pi", functional="yes")
        _call(url, ALICE_KEY, b, "claim_sbc", sbc_name="pi", agent_name="b")
        _call(url, ALICE_KEY, b, "release_sbc", sbc_name="pi", summary="flashed")
        _call(url, ALICE_KEY, b, "claim_sbc", sbc_name="pi", agent_name="b")
        held = manager.get_active_claim("pi")
        result = _call(url, ALICE_KEY, a, "claim_sbc", sbc_name="pi", agent_name="a")
        assert result["status"] == "already_claimed"
        assert result["claim"]["custody_id"] == held.custody_id != custody_a
        custody = result["custody"]
        assert custody["activity_since_your_release"] is True
        assert [h["ended"] for h in custody["holders_since"]] == [
            "active",
            "released",
        ]
        assert custody == manager.get_custody("pi", custody_a)
        mine = _call(url, ALICE_KEY, a, "get_custody", sbc_name="pi")
        assert mine["activity_since_your_release"] is True
        assert manager.get_active_claim("pi").custody_id == held.custody_id

    def test_other_session_while_held_gets_its_own_custody(self, custody_server):
        """A holds; B (same key) is already_claimed and sees A's claim as an
        active holder. A's own view has no other holder."""
        from labctl import mcp_server

        url, manager = custody_server
        a = _open_session(url, ALICE_KEY)
        b = _open_session(url, ALICE_KEY)
        _call(url, ALICE_KEY, a, "claim_sbc", sbc_name="pi", agent_name="a")
        result = _call(url, ALICE_KEY, b, "claim_sbc", sbc_name="pi", agent_name="b")
        assert result["status"] == "already_claimed"
        b_id = f"{mcp_server._SESSION_ID}:alice#{_digest(b)}"
        assert result["custody"] == manager.get_custody("pi", b_id)
        assert result["custody"]["activity_since_your_release"] is True
        assert result["custody"]["holders_since"][0]["agent_name"] == "a"
        full = _call(url, ALICE_KEY, b, "get_custody", sbc_name="pi")
        assert full == {"sbc_name": "pi", **manager.get_custody("pi", b_id, full=True)}
        mine = _call(url, ALICE_KEY, a, "get_custody", sbc_name="pi")
        assert mine["holders_since"] == []

    def test_explicit_id_on_already_claimed_gets_note(self, custody_server):
        url, manager = custody_server
        a = _open_session(url, ALICE_KEY)
        b = _open_session(url, ALICE_KEY)
        _call(url, ALICE_KEY, a, "claim_sbc", sbc_name="pi", agent_name="a")
        result = _call(
            url, ALICE_KEY, b, "claim_sbc", sbc_name="pi", custody_id="job-b"
        )
        assert "not applied" in result["note"]
        assert result["custody"] == manager.get_custody("pi", "job-b")

    def test_other_user_sees_not_functional_release(self, custody_server):
        url, manager = custody_server
        a = _open_session(url, ALICE_KEY)
        bob = _open_session(url, BOB_KEY)
        _call(url, BOB_KEY, bob, "claim_sbc", sbc_name="pi", agent_name="bob")
        _call(url, BOB_KEY, bob, "release_sbc", sbc_name="pi")
        _call(url, ALICE_KEY, a, "claim_sbc", sbc_name="pi", agent_name="a")
        _call(url, ALICE_KEY, a, "release_sbc", sbc_name="pi", functional="no")
        result = _call(url, BOB_KEY, bob, "claim_sbc", sbc_name="pi", agent_name="bob")
        custody = result["custody"]
        assert custody["activity_since_your_release"] is True
        assert custody["warning"] == "last holder a released it as not functional"
        assert len(json.dumps(custody)) <= 1536

    def test_transport_session_id_is_never_shown(self, custody_server):
        """The mcp-session-id is the client's credential for its session:
        custody IDs carry a digest of it, never the value, in the claims
        table, list_claims, the claim result and custody blocks."""
        from labctl import mcp_server

        url, manager = custody_server
        a = _open_session(url, ALICE_KEY)
        b = _open_session(url, ALICE_KEY)
        claimed = _call(url, ALICE_KEY, a, "claim_sbc", sbc_name="pi", agent_name="a")
        _call(url, ALICE_KEY, a, "release_sbc", sbc_name="pi")
        _call(url, ALICE_KEY, b, "claim_sbc", sbc_name="pi", agent_name="b")
        status, listed = _raw_call(url, ALICE_KEY, b, "list_claims")
        assert status == 200
        custody = _call(url, ALICE_KEY, b, "get_custody", sbc_name="pi")
        rows = manager.db.execute("SELECT custody_id FROM claims ORDER BY id")
        stored = [row["custody_id"] for row in rows]
        assert stored == [
            f"{mcp_server._SESSION_ID}:alice#{_digest(a)}",
            f"{mcp_server._SESSION_ID}:alice#{_digest(b)}",
        ]
        for text in (json.dumps(claimed), listed, json.dumps(custody), *stored):
            assert a not in text and b not in text

    def test_restart_without_exit_hook_keeps_the_users_claim(self, custody_server):
        """A SIGTERM restart runs no exit hook: alice's claim stays open,
        and her session on the restarted server (a new process session)
        holds it as its owner (D013): already_claimed, and she releases
        it."""
        from labctl import mcp_server

        url, manager = custody_server
        a = _open_session(url, ALICE_KEY)
        _call(url, ALICE_KEY, a, "claim_sbc", sbc_name="pi", agent_name="a")
        old = manager.get_active_claim("pi")
        with patch.object(mcp_server, "_SESSION_ID", "mcp-http:1-1"):
            a2 = _open_session(url, ALICE_KEY)
            again = _call(url, ALICE_KEY, a2, "claim_sbc", sbc_name="pi")
            assert again["status"] == "already_claimed"
            assert manager.get_active_claim("pi").id == old.id
            released = _call(url, ALICE_KEY, a2, "release_sbc", sbc_name="pi")
        assert released["status"] == "released"
        assert manager.get_active_claim("pi") is None

    def test_interactive_stop_ends_session_claims_as_session_lost(self, custody_server):
        """The server exits through its exit hook (SIGINT, a normal exit)
        with alice's claim held: it ends as session-lost. On the next
        server (a new process session), alice's next session is told her
        claim lapsed when its session ended, and claiming again reports
        the old holder as ended without a statement."""
        from labctl import mcp_server

        url, manager = custody_server
        a = _open_session(url, ALICE_KEY)
        _call(url, ALICE_KEY, a, "claim_sbc", sbc_name="pi", agent_name="a")
        old = manager.get_active_claim("pi")
        mcp_server._release_session_claims()  # what atexit runs
        assert manager.get_active_claim("pi") is None
        mcp_server._REPORTED_LAPSES.clear()
        with patch.object(mcp_server, "_SESSION_ID", "mcp-http:1-1"):
            a2 = _open_session(url, ALICE_KEY)
            status, body = _raw_call(url, ALICE_KEY, a2, "get_claim", sbc_name="pi")
            assert status == 200, body
            content = _rpc_result(body)["content"]
            notices = json.loads(content[1]["text"])
            entry = notices["claim_status"]["pi"]
            assert entry["lapsed"] is True
            assert "because its session ended" in entry["warning"]
            again = _call(url, ALICE_KEY, a2, "claim_sbc", sbc_name="pi")
        mcp_server._REPORTED_LAPSES.clear()
        assert again["status"] == "claimed"
        [holder] = again["custody"]["holders_since"]
        assert holder["custody_id"].startswith(old.custody_id[:8])
        assert holder["statement"] is None
        assert holder["ended"] == "session-lost"
        assert again["custody"]["warning"] == (
            "last holder a ended without a statement (session-lost); state unknown"
        )
