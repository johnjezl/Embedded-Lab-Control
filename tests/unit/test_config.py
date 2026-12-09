"""Unit tests for configuration management."""

import logging
import os
import subprocess
import sys
from pathlib import Path

import pytest

import labctl.core.config as config_module
from labctl.core.config import (
    ClaimsConfig,
    Config,
    DatabaseConfig,
    KasaConfig,
    Ser2NetConfig,
    SerialConfig,
    WebConfig,
    get_default_config,
    load_config,
    save_config,
)


class TestSerialConfig:
    """Tests for SerialConfig dataclass."""

    def test_default_values(self):
        """Test default serial configuration."""
        config = SerialConfig()
        assert config.dev_dir == Path("/dev/lab")
        assert config.base_tcp_port == 4000
        assert config.default_baud == 115200


class TestSer2NetConfig:
    """Tests for Ser2NetConfig dataclass."""

    def test_default_values(self):
        """Test default ser2net configuration."""
        config = Ser2NetConfig()
        assert config.config_file == Path("/etc/ser2net.yaml")
        assert config.enabled is True


class TestWebConfig:
    """Tests for WebConfig dataclass."""

    def test_default_values(self):
        """Test default web configuration."""
        config = WebConfig()
        assert config.cert_file == ""
        assert config.key_file == ""

    def test_from_dict(self):
        """Test WebConfig values populated from Config.from_dict."""
        data = {
            "web": {
                "cert_file": "/etc/ssl/cert.pem",
                "key_file": "/etc/ssl/key.pem",
            }
        }
        config = Config.from_dict(data)
        assert config.web.cert_file == "/etc/ssl/cert.pem"
        assert config.web.key_file == "/etc/ssl/key.pem"

    def test_to_dict(self):
        """Test WebConfig values appear in Config.to_dict."""
        config = Config()
        config.web.cert_file = "/path/to/cert"
        config.web.key_file = "/path/to/key"
        data = config.to_dict()

        assert data["web"]["cert_file"] == "/path/to/cert"
        assert data["web"]["key_file"] == "/path/to/key"

    def test_roundtrip(self):
        """Test WebConfig survives to_dict/from_dict roundtrip."""
        original = Config()
        original.web.cert_file = "/etc/ssl/lab.crt"
        original.web.key_file = "/etc/ssl/lab.key"
        data = original.to_dict()
        restored = Config.from_dict(data)

        assert restored.web.cert_file == original.web.cert_file
        assert restored.web.key_file == original.web.key_file


class TestKasaConfig:
    """Tests for KasaConfig dataclass."""

    def test_default_values(self):
        """Test default kasa configuration."""
        config = KasaConfig()
        assert config.username == ""
        assert config.password == ""

    def test_from_dict(self):
        """Test KasaConfig values populated from Config.from_dict."""
        data = {
            "kasa": {
                "username": "user@example.com",
                "password": "secret123",
            }
        }
        config = Config.from_dict(data)
        assert config.kasa.username == "user@example.com"
        assert config.kasa.password == "secret123"


class TestMcpHostPathConfig:
    """mcp.allowed_read_paths / allowed_write_paths (D012)."""

    def test_default_denies_all(self):
        config = Config.from_dict({})
        assert config.mcp.allowed_read_paths == []
        assert config.mcp.allowed_write_paths == []

    def test_from_dict(self):
        config = Config.from_dict(
            {
                "mcp": {
                    "allowed_read_paths": ["/var/lib/labctl/images", "/srv/fw"],
                    "allowed_write_paths": ["/var/lib/labctl/output"],
                }
            }
        )
        assert config.mcp.allowed_read_paths == ["/var/lib/labctl/images", "/srv/fw"]
        assert config.mcp.allowed_write_paths == ["/var/lib/labctl/output"]

    def test_single_string_accepted(self):
        config = Config.from_dict({"mcp": {"allowed_read_paths": "/srv/fw"}})
        assert config.mcp.allowed_read_paths == ["/srv/fw"]

    def test_tilde_and_env_expanded(self, monkeypatch):
        monkeypatch.setenv("HOME", "/home/tester")
        monkeypatch.setenv("FW_DIR", "/srv/fw")
        config = Config.from_dict(
            {"mcp": {"allowed_read_paths": ["~/images", "$FW_DIR/boards"]}}
        )
        assert config.mcp.allowed_read_paths == [
            "/home/tester/images",
            "/srv/fw/boards",
        ]

    def test_relative_and_bad_entries_skipped(self, caplog):
        with caplog.at_level(logging.WARNING):
            config = Config.from_dict(
                {"mcp": {"allowed_read_paths": ["images", "", 42, "/ok"]}}
            )
        assert config.mcp.allowed_read_paths == ["/ok"]
        assert "not absolute" in caplog.text

    def test_non_list_ignored(self, caplog):
        with caplog.at_level(logging.WARNING):
            config = Config.from_dict({"mcp": {"allowed_write_paths": {"a": 1}}})
        assert config.mcp.allowed_write_paths == []
        assert "must be a list" in caplog.text

    def test_roundtrip(self):
        original = Config.from_dict(
            {
                "mcp": {
                    "allowed_read_paths": ["/a"],
                    "allowed_write_paths": ["/b"],
                }
            }
        )
        restored = Config.from_dict(original.to_dict())
        assert restored.mcp.allowed_read_paths == ["/a"]
        assert restored.mcp.allowed_write_paths == ["/b"]


class TestMcpConfirmConfig:
    """mcp.confirm_destructive / mcp.confirm_exempt (D012)."""

    def test_defaults_on_no_exemptions(self):
        config = Config.from_dict({})
        assert config.mcp.confirm_destructive is True
        assert config.mcp.confirm_exempt == []

    def test_from_dict_and_roundtrip(self):
        config = Config.from_dict(
            {"mcp": {"confirm_destructive": False, "confirm_exempt": ["serial_send"]}}
        )
        assert config.mcp.confirm_destructive is False
        assert config.mcp.confirm_exempt == ["serial_send"]
        restored = Config.from_dict(config.to_dict())
        assert restored.mcp.confirm_exempt == ["serial_send"]

    def test_blank_value_keeps_confirmation_on(self, tmp_path):
        """Review #2 of #15: `confirm_destructive:` with no value parses as
        None; bool(None) is False and silently disabled the safety step."""
        from labctl.core.config import load_config

        cfg = tmp_path / "config.yaml"
        cfg.write_text("mcp:\n  confirm_destructive:\n")
        assert load_config(cfg).mcp.confirm_destructive is True

    def test_explicit_false_turns_it_off(self, tmp_path):
        from labctl.core.config import load_config

        cfg = tmp_path / "config.yaml"
        cfg.write_text("mcp:\n  confirm_destructive: false\n")
        assert load_config(cfg).mcp.confirm_destructive is False

    def test_non_boolean_keeps_it_on_with_warning(self, caplog):
        with caplog.at_level(logging.WARNING):
            config = Config.from_dict({"mcp": {"confirm_destructive": "maybe"}})
        assert config.mcp.confirm_destructive is True
        assert "must be true or false" in caplog.text

    def test_exempt_single_string_and_bad_entries(self, caplog):
        assert Config.from_dict(
            {"mcp": {"confirm_exempt": "serial_send"}}
        ).mcp.confirm_exempt == ["serial_send"]
        with caplog.at_level(logging.WARNING):
            config = Config.from_dict({"mcp": {"confirm_exempt": ["power_off", 3]}})
        assert config.mcp.confirm_exempt == ["power_off"]
        assert "non-string" in caplog.text


class TestMcpAdminActuatorOpsConfig:
    """mcp.allow_admin_actuator_ops grants privileged actuator tools: only
    an explicit boolean true turns it on."""

    def test_default_off(self):
        assert Config.from_dict({}).mcp.allow_admin_actuator_ops is False

    def test_explicit_true(self):
        config = Config.from_dict({"mcp": {"allow_admin_actuator_ops": True}})
        assert config.mcp.allow_admin_actuator_ops is True

    @pytest.mark.parametrize("value", ['"false"', '"no"', '"true"', "1", "maybe"])
    def test_non_boolean_stays_off_with_warning(self, tmp_path, caplog, value):
        """A quoted "false" used to turn the gate on (bool("false"))."""
        from labctl.core.config import load_config

        cfg = tmp_path / "config.yaml"
        cfg.write_text(f"mcp:\n  allow_admin_actuator_ops: {value}\n")
        with caplog.at_level(logging.WARNING):
            assert load_config(cfg).mcp.allow_admin_actuator_ops is False
        assert "allow_admin_actuator_ops must be true or false" in caplog.text

    def test_warning_logged_once(self, caplog):
        """The MCP HTTP server re-reads the config per request."""
        with caplog.at_level(logging.WARNING):
            for _ in range(3):
                Config.from_dict({"mcp": {"allow_admin_actuator_ops": "false"}})
        assert caplog.text.count("allow_admin_actuator_ops must be") == 1

    def test_blank_stays_off(self, tmp_path):
        from labctl.core.config import load_config

        cfg = tmp_path / "config.yaml"
        cfg.write_text("mcp:\n  allow_admin_actuator_ops:\n")
        assert load_config(cfg).mcp.allow_admin_actuator_ops is False


class TestBaseTcpPortConfig:
    """serial.base_tcp_port: a TCP port number, else 4000 with a warning."""

    @pytest.mark.parametrize("value", [0, 65536, -1, "5000", True, 4000.5])
    def test_invalid_keeps_default_with_warning(self, caplog, value):
        with caplog.at_level(logging.WARNING):
            config = Config.from_dict({"serial": {"base_tcp_port": value}})
        assert config.serial.base_tcp_port == 4000
        assert "base_tcp_port must be a TCP port number" in caplog.text

    @pytest.mark.parametrize("value", ["0", "70000"])
    def test_env_out_of_range_ignored(self, monkeypatch, caplog, value):
        from labctl.core.config import load_config

        monkeypatch.setenv("LABCTL_BASE_TCP_PORT", value)
        with caplog.at_level(logging.WARNING):
            assert load_config().serial.base_tcp_port == 4000
        assert "LABCTL_BASE_TCP_PORT must be a TCP port number" in caplog.text


class TestStatusRetentionConfig:
    def test_default(self):
        assert Config.from_dict({}).health.status_retention_days == 30

    def test_set(self):
        config = Config.from_dict({"health": {"status_retention_days": 7}})
        assert config.health.status_retention_days == 7

    def test_zero_keeps_all(self):
        config = Config.from_dict({"health": {"status_retention_days": 0}})
        assert config.health.status_retention_days == 0

    @pytest.mark.parametrize("value", [-3, "7", 1.5, True])
    def test_invalid_keeps_default(self, caplog, value):
        with caplog.at_level(logging.WARNING):
            config = Config.from_dict({"health": {"status_retention_days": value}})
        assert config.health.status_retention_days == 30
        assert "status_retention_days must be a whole number" in caplog.text


class TestRemovedConfigKeys:
    """Keys that were parsed but never acted on are gone; a config that
    still sets one loads, with one warning per key."""

    @pytest.mark.parametrize(
        "section,key",
        [
            ("proxy", "enabled"),
            ("proxy", "log_retention_days"),
            ("proxy", "idle_timeout"),
            ("health", "update_status_on_check"),
        ],
    )
    def test_warns_once_and_loads(self, caplog, section, key):
        with caplog.at_level(logging.WARNING):
            for _ in range(3):
                config = Config.from_dict({section: {key: 1}})
        assert caplog.text.count(f"{section}.{key} is no longer supported") == 1
        assert key not in config.to_dict()[section]

    def test_no_warning_without_them(self, caplog):
        with caplog.at_level(logging.WARNING):
            Config.from_dict({"proxy": {"port_base": 6000}, "health": {}})
        assert "no longer supported" not in caplog.text

    def test_proxy_enabled_env_ignored_with_warning(self, monkeypatch, caplog):
        from labctl.core.config import load_config

        monkeypatch.setenv("LABCTL_PROXY_ENABLED", "false")
        with caplog.at_level(logging.WARNING):
            config = load_config()
        assert not hasattr(config.proxy, "enabled")
        assert "LABCTL_PROXY_ENABLED is no longer supported" in caplog.text


class TestExclusiveConfigEnv:
    """Review #8 of #14: `labctl -c FILE mcp` exports FILE via LABCTL_CONFIG;
    with LABCTL_CONFIG_EXCLUSIVE=1 a missing/broken FILE must give defaults
    (deny-all), never fall through to another config with other settings."""

    @pytest.fixture
    def user_config(self, tmp_path, monkeypatch):
        home = tmp_path / "home"
        (home / ".config" / "labctl").mkdir(parents=True)
        (home / ".config" / "labctl" / "config.yaml").write_text(
            "mcp:\n  allowed_read_paths: [/from/user/config]\n"
        )
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
        monkeypatch.delenv("LABCTL_CONFIG_EXCLUSIVE", raising=False)
        return tmp_path

    @pytest.mark.parametrize("broken", ["missing", "yaml_error"])
    def test_exclusive_never_falls_through(self, user_config, monkeypatch, broken):
        from labctl.core.config import load_config

        cfg = user_config / "explicit.yaml"
        if broken == "yaml_error":
            cfg.write_text("mcp: [unclosed\n")
        monkeypatch.setenv("LABCTL_CONFIG", str(cfg))
        monkeypatch.setenv("LABCTL_CONFIG_EXCLUSIVE", "1")

        assert load_config().mcp.allowed_read_paths == []  # defaults, deny-all

    def test_non_exclusive_keeps_documented_fallback(self, user_config, monkeypatch):
        from labctl.core.config import load_config

        monkeypatch.setenv("LABCTL_CONFIG", str(user_config / "missing.yaml"))

        assert load_config().mcp.allowed_read_paths == ["/from/user/config"]


class TestEmptyOrMalformedSections:
    """Review #4 of #14: `mcp:` with only commented-out entries parses as
    None and crashed every labctl command (true for any section)."""

    def test_empty_mcp_section_is_deny_all(self, tmp_path):
        from labctl.core.config import load_config

        cfg = tmp_path / "config.yaml"
        cfg.write_text(
            "mcp:\n" "  # allowed_read_paths:\n" "  #   - /var/lib/labctl/images\n"
        )
        config = load_config(cfg)
        assert config.mcp.allowed_read_paths == []
        assert config.mcp.allowed_write_paths == []

    def test_any_empty_section_loads(self):
        sections = ["serial", "ser2net", "proxy", "health", "auth", "web"]
        sections += ["kasa", "claims", "mcp", "database"]
        config = Config.from_dict({name: None for name in sections})
        assert config.mcp.allowed_read_paths == []

    def test_non_mapping_section_ignored_with_warning(self, caplog):
        with caplog.at_level(logging.WARNING):
            config = Config.from_dict({"mcp": ["/not", "/a/mapping"]})
        assert config.mcp.allowed_read_paths == []
        assert "'mcp' is not a mapping" in caplog.text


class TestClaimsConfig:
    """Tests for ClaimsConfig dataclass."""

    def test_default_values(self):
        config = ClaimsConfig()
        assert config.enabled is True
        assert config.default_duration_minutes == 30
        assert config.max_duration_minutes == 1440
        assert config.min_duration_minutes == 1
        assert config.grace_period_seconds == 60
        assert config.auto_prune_released_after_days == 30
        assert config.require_agent_name is False

    def test_from_dict(self):
        data = {
            "claims": {
                "enabled": False,
                "default_duration_minutes": 15,
                "max_duration_minutes": 120,
                "grace_period_seconds": 30,
                "require_agent_name": True,
            }
        }
        config = Config.from_dict(data)
        assert config.claims.enabled is False
        assert config.claims.default_duration_minutes == 15
        assert config.claims.max_duration_minutes == 120
        assert config.claims.grace_period_seconds == 30
        assert config.claims.require_agent_name is True

    def test_roundtrip(self):
        original = Config()
        original.claims.enabled = False
        original.claims.max_duration_minutes = 720
        original.claims.require_agent_name = True
        restored = Config.from_dict(original.to_dict())
        assert restored.claims.enabled is False
        assert restored.claims.max_duration_minutes == 720
        assert restored.claims.require_agent_name is True


class TestClaimsConfigValidation:
    """Tests for ClaimsConfig.validate() bounds clamping."""

    def test_valid_config_no_warnings(self):
        c = ClaimsConfig()
        assert c.validate() == []

    def test_min_below_one_clamped(self):
        c = ClaimsConfig(min_duration_minutes=0)
        warnings = c.validate()
        assert len(warnings) == 1
        assert c.min_duration_minutes == 1

    def test_max_below_min_clamped(self):
        c = ClaimsConfig(min_duration_minutes=10, max_duration_minutes=5)
        warnings = c.validate()
        assert any("max" in w.lower() for w in warnings)
        assert c.max_duration_minutes == 10

    def test_default_outside_range_clamped(self):
        c = ClaimsConfig(
            min_duration_minutes=10,
            max_duration_minutes=60,
            default_duration_minutes=5,
        )
        warnings = c.validate()
        assert any("default" in w.lower() for w in warnings)
        assert c.default_duration_minutes == 10

    def test_negative_grace_clamped(self):
        c = ClaimsConfig(grace_period_seconds=-1)
        c.validate()
        assert c.grace_period_seconds == 0

    def test_prune_days_below_one_clamped(self):
        c = ClaimsConfig(auto_prune_released_after_days=0)
        c.validate()
        assert c.auto_prune_released_after_days == 1

    def test_validation_runs_on_from_dict(self):
        """Config.from_dict triggers validate — invalid values get clamped."""
        data = {
            "claims": {
                "min_duration_minutes": 0,
                "max_duration_minutes": -1,
            }
        }
        config = Config.from_dict(data)
        assert config.claims.min_duration_minutes == 1
        assert config.claims.max_duration_minutes == 1


class TestConfig:
    """Tests for main Config class."""

    def test_default_values(self):
        """Test default configuration values."""
        config = Config()
        assert isinstance(config.serial, SerialConfig)
        assert isinstance(config.ser2net, Ser2NetConfig)
        assert config.log_level == "WARNING"

    def test_from_dict_empty(self):
        """Test creating config from empty dict uses defaults."""
        config = Config.from_dict({})
        assert config.serial.dev_dir == Path("/dev/lab")
        assert config.serial.base_tcp_port == 4000

    def test_from_dict_custom_values(self):
        """Test creating config from dict with custom values."""
        data = {
            "serial": {
                "dev_dir": "/custom/dev",
                "base_tcp_port": 5000,
                "default_baud": 9600,
            },
            "ser2net": {
                "config_file": "/custom/ser2net.yaml",
                "enabled": False,
            },
            "database_path": "/custom/db.sqlite",
            "log_level": "DEBUG",
        }
        config = Config.from_dict(data)

        assert config.serial.dev_dir == Path("/custom/dev")
        assert config.serial.base_tcp_port == 5000
        assert config.serial.default_baud == 9600
        assert config.ser2net.config_file == Path("/custom/ser2net.yaml")
        assert config.ser2net.enabled is False
        assert config.database_path == Path("/custom/db.sqlite")
        assert config.log_level == "DEBUG"

    def test_to_dict(self):
        """Test converting config to dict."""
        config = Config()
        data = config.to_dict()

        assert "serial" in data
        assert "ser2net" in data
        assert "database_path" in data
        assert "log_level" in data
        assert data["serial"]["dev_dir"] == "/dev/lab"

    def test_roundtrip(self):
        """Test config survives to_dict/from_dict roundtrip."""
        original = Config()
        data = original.to_dict()
        restored = Config.from_dict(data)

        assert restored.serial.dev_dir == original.serial.dev_dir
        assert restored.serial.base_tcp_port == original.serial.base_tcp_port
        assert restored.ser2net.enabled == original.ser2net.enabled


class TestLoadConfig:
    """Tests for load_config function."""

    def test_load_default_config(self):
        """Test loading config with no file returns defaults."""
        config = load_config()
        assert isinstance(config, Config)
        assert config.serial.dev_dir == Path("/dev/lab")

    def test_load_from_explicit_path(self, tmp_path):
        """Test loading config from explicit path."""
        config_file = tmp_path / "config.yaml"
        config_file.write_text("""
serial:
  base_tcp_port: 6000
log_level: WARNING
""")
        config = load_config(config_file)
        assert config.serial.base_tcp_port == 6000
        assert config.log_level == "WARNING"

    def test_env_override_dev_dir(self, monkeypatch):
        """Test LABCTL_DEV_DIR environment override."""
        monkeypatch.setenv("LABCTL_DEV_DIR", "/custom/dev/path")
        config = load_config()
        assert config.serial.dev_dir == Path("/custom/dev/path")

    def test_env_override_tcp_port(self, monkeypatch):
        """Test LABCTL_BASE_TCP_PORT environment override."""
        monkeypatch.setenv("LABCTL_BASE_TCP_PORT", "7000")
        config = load_config()
        assert config.serial.base_tcp_port == 7000

    def test_env_override_log_level(self, monkeypatch):
        """Test LABCTL_LOG_LEVEL environment override."""
        monkeypatch.setenv("LABCTL_LOG_LEVEL", "DEBUG")
        config = load_config()
        assert config.log_level == "DEBUG"

    def test_env_override_invalid_port(self, monkeypatch):
        """Test invalid LABCTL_BASE_TCP_PORT is ignored."""
        monkeypatch.setenv("LABCTL_BASE_TCP_PORT", "not-a-number")
        config = load_config()
        assert config.serial.base_tcp_port == 4000  # Default

    def test_expands_tilde_database_path_from_config(self, tmp_path, monkeypatch):
        """Config file paths should expand '~' against the active HOME."""
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))

        config_file = tmp_path / "config.yaml"
        config_file.write_text("database_path: ~/.config/labctl/shared.db\n")

        config = load_config(config_file)

        assert config.database_path == home / ".config" / "labctl" / "shared.db"

    def test_system_config_used_when_user_config_missing(self, tmp_path, monkeypatch):
        """Users without personal config should fall back to the system config."""
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))

        system_config = tmp_path / "etc" / "labctl" / "config.yaml"
        system_config.parent.mkdir(parents=True)
        system_config.write_text(
            "database_path: /var/lib/labctl/.config/labctl/labctl.db\n"
        )

        monkeypatch.setattr(
            config_module,
            "SYSTEM_CONFIG_FILE",
            system_config,
        )
        monkeypatch.setattr(
            config_module,
            "_default_config_file",
            lambda: home / ".config" / "labctl" / "config.yaml",
        )

        config = load_config()

        assert config.database_path == Path("/var/lib/labctl/.config/labctl/labctl.db")

    def test_env_override_database_path_expands_tilde(self, tmp_path, monkeypatch):
        """Environment overrides should normalize '~' paths too."""
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("LABCTL_DATABASE_PATH", "~/.config/labctl/override.db")

        config = load_config()

        assert config.database_path == home / ".config" / "labctl" / "override.db"


class TestTestsNeverSeeTheRealConfig:
    """conftest._no_real_config: on a lab host, a test that loads config
    without naming a file must not reach /etc/labctl/config.yaml (whose
    database is production) or the developer's own config."""

    def test_search_finds_nothing_and_paths_are_private(self, _isolated_home):
        config = load_config(fresh=True)
        assert config.source_path is None
        assert config_module.SYSTEM_CONFIG_FILE != Path("/etc/labctl/config.yaml")
        assert not config_module.SYSTEM_CONFIG_FILE.exists()
        for path in (
            config.database_path,
            config.health.alert_log_path,
            config.proxy.log_dir,
        ):
            assert Path(path).is_relative_to(_isolated_home)

    def test_child_processes_are_isolated_too(self, _isolated_home):
        # A child doesn't inherit monkeypatch, only the environment.
        script = (
            "from labctl.core.config import load_config, SYSTEM_CONFIG_FILE\n"
            "c = load_config()\n"
            "print(c.source_path, SYSTEM_CONFIG_FILE, c.database_path, sep='\\n')"
        )
        result = subprocess.run(
            [sys.executable, "-c", script], capture_output=True, text=True, timeout=60
        )
        assert result.returncode == 0, result.stderr
        source, system, database = result.stdout.splitlines()
        assert source == "None"
        assert Path(system).is_relative_to(_isolated_home)
        assert Path(database).is_relative_to(_isolated_home)

    @pytest.mark.parametrize("value", [None, ""])
    def test_system_config_default_without_override(self, value):
        # The fixture always sets LABCTL_SYSTEM_CONFIG; check the default a
        # real install gets (without loading that file).
        env = {k: v for k, v in os.environ.items() if k != "LABCTL_SYSTEM_CONFIG"}
        if value is not None:
            env["LABCTL_SYSTEM_CONFIG"] = value
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                "from labctl.core.config import SYSTEM_CONFIG_FILE as f; print(f)",
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "/etc/labctl/config.yaml"

    def test_system_config_override_expanded(self, _isolated_home):
        env = dict(os.environ, LABCTL_SYSTEM_CONFIG="~/lab/config.yaml")
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                "from labctl.core.config import SYSTEM_CONFIG_FILE as f; print(f)",
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == str(_isolated_home / "lab" / "config.yaml")


class TestSaveConfig:
    """Tests for save_config function."""

    def test_save_config(self, tmp_path):
        """Test saving config to file."""
        config = Config()
        config_file = tmp_path / "subdir" / "config.yaml"

        save_config(config, config_file)

        assert config_file.exists()
        content = config_file.read_text()
        assert "serial:" in content
        assert "dev_dir:" in content

    def test_save_and_load_roundtrip(self, tmp_path):
        """Test config survives save/load roundtrip."""
        original = Config()
        original.serial.base_tcp_port = 8000
        original.log_level = "ERROR"

        config_file = tmp_path / "config.yaml"
        save_config(original, config_file)
        loaded = load_config(config_file)

        assert loaded.serial.base_tcp_port == 8000
        assert loaded.log_level == "ERROR"


class TestGetDefaultConfig:
    """Tests for get_default_config function."""

    def test_returns_config(self):
        """Test get_default_config returns Config instance."""
        config = get_default_config()
        assert isinstance(config, Config)

    def test_returns_defaults(self):
        """Test get_default_config returns default values."""
        config = get_default_config()
        assert config.serial.dev_dir == Path("/dev/lab")
        assert config.serial.base_tcp_port == 4000


class TestConfigLoadLogging:
    """Tests for config load error logging."""

    def test_invalid_yaml_logs_warning(self, tmp_path, caplog):
        """Test that invalid YAML logs a warning and falls back."""
        bad_config = tmp_path / "labctl.yaml"
        bad_config.write_text("{{invalid yaml::: [")

        with caplog.at_level(logging.WARNING, logger="labctl.core.config"):
            config = load_config(bad_config)

        assert any("Failed to load config" in r.message for r in caplog.records)
        # Should return defaults since the config file failed
        assert isinstance(config, Config)

    def test_unreadable_system_config_logs_warning_and_falls_back(
        self, monkeypatch, caplog
    ):
        """Unreadable config candidates should not crash config discovery."""
        denied = PermissionError(13, "Permission denied", "/etc/labctl/config.yaml")

        monkeypatch.setattr(
            config_module,
            "_default_config_file",
            lambda: Path("/nonexistent/user-config.yaml"),
        )
        monkeypatch.setattr(
            config_module,
            "SYSTEM_CONFIG_FILE",
            Path("/etc/labctl/config.yaml"),
        )

        original_stat = config_module.os.stat

        def fake_stat(path, *args, **kwargs):
            if Path(path) == Path("/etc/labctl/config.yaml"):
                raise denied
            return original_stat(path, *args, **kwargs)

        monkeypatch.setattr(config_module.os, "stat", fake_stat)

        with caplog.at_level(logging.DEBUG, logger="labctl.core.config"):
            config = load_config()

        assert isinstance(config, Config)
        # Debug, not a warning on every command for users outside the group.
        records = [
            r for r in caplog.records if "Failed to access config path" in r.message
        ]
        assert records and all(r.levelno == logging.DEBUG for r in records)
        # Recorded, so `labctl mcp --check` doesn't mistake it for "no config".
        assert config.load_errors == [
            "/etc/labctl/config.yaml: [Errno 13] Permission denied: "
            "'/etc/labctl/config.yaml'"
        ]


class TestDatabaseConfig:
    """Database connection tuning knobs."""

    def test_default_timeout_seconds(self):
        cfg = DatabaseConfig()
        assert cfg.timeout_seconds == 10.0

    def test_from_dict_picks_up_timeout(self):
        cfg = Config.from_dict({"database": {"timeout_seconds": 25.0}})
        assert cfg.database.timeout_seconds == 25.0

    def test_from_dict_default_when_section_missing(self):
        cfg = Config.from_dict({})
        assert cfg.database.timeout_seconds == 10.0

    def test_roundtrip(self):
        original = Config.from_dict({"database": {"timeout_seconds": 17.5}})
        roundtripped = Config.from_dict(original.to_dict())
        assert roundtripped.database.timeout_seconds == 17.5

    def test_env_override_applies(self, monkeypatch):
        """LABCTL_DATABASE_TIMEOUT overrides config.yaml."""
        monkeypatch.setenv("LABCTL_DATABASE_TIMEOUT", "20.5")
        config = load_config()
        assert config.database.timeout_seconds == 20.5

    def test_env_override_ignores_garbage(self, monkeypatch):
        """A non-numeric env value is silently ignored (consistent
        with the other LABCTL_* overrides), keeping config default."""
        monkeypatch.setenv("LABCTL_DATABASE_TIMEOUT", "not-a-number")
        config = load_config()
        assert config.database.timeout_seconds == 10.0


class TestPowerSamplingConfig:
    """power_sampling (#94 part 2): the monitor daemon's power poller."""

    def test_defaults(self):
        cfg = Config.from_dict({}).power_sampling

        assert cfg.enabled is True
        assert cfg.sample_interval_seconds == 5.0
        assert cfg.watch_hz == 3.0
        assert cfg.strip_queries_per_second == 4.0
        assert cfg.retention_days == 7
        assert cfg.max_watch_minutes == 120

    def test_values_and_round_trip(self):
        data = {
            "power_sampling": {
                "enabled": False,
                "sample_interval_seconds": 2,
                "watch_hz": 2.5,
                "strip_queries_per_second": 5,
                "retention_days": 0,
                "max_watch_minutes": 30,
            }
        }
        cfg = Config.from_dict(data)

        assert cfg.power_sampling.enabled is False
        assert cfg.power_sampling.sample_interval_seconds == 2.0
        assert cfg.power_sampling.retention_days == 0
        assert Config.from_dict(cfg.to_dict()).power_sampling == cfg.power_sampling

    @pytest.mark.parametrize(
        "key, value, default",
        [
            ("sample_interval_seconds", 0, 5.0),
            ("watch_hz", -1, 3.0),
            ("strip_queries_per_second", "fast", 4.0),
            ("retention_days", -2, 7),
            ("max_watch_minutes", 0, 120),
            ("enabled", "no", True),
            ("sample_interval_seconds", float("nan"), 5.0),
            ("strip_queries_per_second", float("inf"), 4.0),
        ],
    )
    def test_bad_values_keep_the_default(self, key, value, default, caplog):
        with caplog.at_level(logging.WARNING):
            cfg = Config.from_dict({"power_sampling": {key: value}})

        assert getattr(cfg.power_sampling, key) == default
        assert key in caplog.text
