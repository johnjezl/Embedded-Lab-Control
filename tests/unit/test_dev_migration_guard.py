"""Development code refuses to change an existing database's schema unless
LABCTL_ALLOW_DEV_MIGRATION lists its directory (#112, D020).

The guard's two inputs are patched here, never taken from the real
environment: whether this is development code (``is_development_code``,
or the site-packages directories it compares with) and the variable."""

import os
import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest

from labctl.core import database as database_mod
from labctl.core.database import (
    ALLOW_DEV_MIGRATION_ENV,
    SCHEMA_VERSION,
    Database,
    DatabaseRefusedError,
    DevMigrationRefusedError,
    SchemaTooNewError,
    is_development_code,
)

SCHEMA_V17 = Path(__file__).resolve().parents[1] / "fixtures" / "schema_v17.sql"


def _v17(path: Path) -> Path:
    """A v17 database in rollback-journal mode (the WAL pragma would
    change its header, so a byte comparison also catches that)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA_V17.read_text())
    conn.close()
    return path


def _version(path: Path) -> int:
    conn = sqlite3.connect(path)
    try:
        return conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0]
    finally:
        conn.close()


def _snapshot(directory: Path) -> dict:
    """Every file in ``directory`` and its bytes."""
    return {p.name: p.read_bytes() for p in directory.iterdir() if p.is_file()}


@pytest.fixture
def dev_code():
    with patch.object(database_mod, "is_development_code", return_value=True):
        yield


@pytest.fixture
def installed_code():
    with patch.object(database_mod, "is_development_code", return_value=False):
        yield


@pytest.fixture
def allow(monkeypatch):
    """Set LABCTL_ALLOW_DEV_MIGRATION to the given directories (it replaces
    conftest's pytest-wide value)."""

    def set_dirs(*dirs):
        monkeypatch.setenv(ALLOW_DEV_MIGRATION_ENV, os.pathsep.join(map(str, dirs)))

    return set_dirs


class TestIsDevelopmentCode:
    """Installed means labctl's package directory is inside the running
    interpreter's site-packages (purelib, platlib, user site)."""

    def _sites(self, monkeypatch, tmp_path, user_site=False):
        purelib = tmp_path / "venv" / "lib" / "site-packages"
        platlib = tmp_path / "venv" / "lib64" / "site-packages"
        user = tmp_path / "home" / ".local" / "site-packages"
        for d in (purelib, platlib, user):
            d.mkdir(parents=True)
        monkeypatch.setattr(
            database_mod.sysconfig,
            "get_paths",
            lambda: {"purelib": str(purelib), "platlib": str(platlib)},
        )
        monkeypatch.setattr(database_mod.site, "getsitepackages", lambda: [])
        monkeypatch.setattr(database_mod.site, "ENABLE_USER_SITE", user_site)
        monkeypatch.setattr(database_mod.site, "getusersitepackages", lambda: str(user))
        return purelib, platlib, user

    def test_installed_in_purelib(self, monkeypatch, tmp_path):
        purelib, _, _ = self._sites(monkeypatch, tmp_path)
        assert not is_development_code(purelib / "labctl")

    def test_installed_in_platlib(self, monkeypatch, tmp_path):
        _, platlib, _ = self._sites(monkeypatch, tmp_path)
        assert not is_development_code(platlib / "labctl")

    def test_source_tree_is_development(self, monkeypatch, tmp_path):
        """PYTHONPATH=src, and an editable install, import from the tree."""
        self._sites(monkeypatch, tmp_path)
        assert is_development_code(tmp_path / "checkout" / "src" / "labctl")

    def test_user_site_counts_only_when_enabled(self, monkeypatch, tmp_path):
        _, _, user = self._sites(monkeypatch, tmp_path, user_site=True)
        assert not is_development_code(user / "labctl")
        monkeypatch.setattr(database_mod.site, "ENABLE_USER_SITE", False)
        assert is_development_code(user / "labctl")

    def test_system_site_packages(self, monkeypatch, tmp_path):
        """A venv with system site packages, or a distribution's
        dist-packages: an installed labctl there is installed code."""
        self._sites(monkeypatch, tmp_path)
        system = tmp_path / "usr" / "lib" / "python3" / "dist-packages"
        system.mkdir(parents=True)
        monkeypatch.setattr(database_mod.site, "getsitepackages", lambda: [str(system)])
        assert not is_development_code(system / "labctl")

    def test_symlink_into_site_packages_from_a_tree(self, monkeypatch, tmp_path):
        """A symlink in site-packages to a source tree (a link-tree editable
        install) resolves to the tree: development code."""
        purelib, _, _ = self._sites(monkeypatch, tmp_path)
        tree = tmp_path / "checkout" / "src" / "labctl"
        tree.mkdir(parents=True)
        (purelib / "labctl").symlink_to(tree)
        assert is_development_code(purelib / "labctl")

    def test_site_packages_behind_a_symlink(self, monkeypatch, tmp_path):
        """/opt/labctl -> /data/labctl: both sides are resolved."""
        real = tmp_path / "data" / "venv" / "site-packages"
        (real / "labctl").mkdir(parents=True)
        link = tmp_path / "opt"
        link.symlink_to(tmp_path / "data")
        monkeypatch.setattr(
            database_mod.sysconfig,
            "get_paths",
            lambda: {"purelib": str(link / "venv" / "site-packages"), "platlib": ""},
        )
        monkeypatch.setattr(database_mod.site, "getsitepackages", lambda: [])
        monkeypatch.setattr(database_mod.site, "ENABLE_USER_SITE", False)
        assert not is_development_code(real / "labctl")

    def test_this_checkout_defaults_to_labctl_file(self, monkeypatch, tmp_path):
        """With no argument it judges labctl.__file__."""
        import labctl

        monkeypatch.setattr(
            database_mod.sysconfig,
            "get_paths",
            lambda: {
                "purelib": str(Path(labctl.__file__).parent.parent),
                "platlib": "",
            },
        )
        monkeypatch.setattr(database_mod.site, "ENABLE_USER_SITE", False)
        assert not is_development_code()


class TestRefused:
    def test_old_schema_outside_allowed_dirs_refused_unchanged(
        self, dev_code, allow, tmp_path
    ):
        """The incident (#112): a v17 database opened by development code."""
        allow(tmp_path / "scratch")
        prod = _v17(tmp_path / "prod" / "labctl.db")
        before = _snapshot(prod.parent)
        with pytest.raises(DevMigrationRefusedError) as exc:
            Database(prod).initialize()
        message = str(exc.value)
        assert str(prod) in message
        assert "v17" in message
        assert f"v{SCHEMA_VERSION}" in message
        assert ALLOW_DEV_MIGRATION_ENV in message
        assert _snapshot(prod.parent) == before
        assert _version(prod) == 17

    def test_wal_database_with_uncheckpointed_frames_untouched(
        self, dev_code, allow, tmp_path
    ):
        """A WAL database a crashed process left frames in: the probe is
        read-only, so it doesn't checkpoint them into the file on close.
        The database and its WAL keep their bytes (the -shm index is a
        cache SQLite may rebuild)."""
        import subprocess
        import sys

        allow(tmp_path / "scratch")
        db = tmp_path / "prod" / "labctl.db"
        db.parent.mkdir()
        script = (
            "import os, sqlite3, sys\n"
            "c = sqlite3.connect(sys.argv[1])\n"
            "c.execute('PRAGMA journal_mode=WAL')\n"
            "c.execute('PRAGMA wal_autocheckpoint=0')\n"
            "c.executescript(open(sys.argv[2]).read())\n"
            "c.commit()\n"
            "os._exit(0)\n"
        )
        subprocess.run(
            [sys.executable, "-c", script, str(db), str(SCHEMA_V17)], check=True
        )
        wal = db.with_name(db.name + "-wal")
        assert wal.stat().st_size > 0
        before = (db.read_bytes(), wal.read_bytes())
        with pytest.raises(DevMigrationRefusedError):
            Database(db).initialize()
        assert (db.read_bytes(), wal.read_bytes()) == before

    def test_subclass_of_the_handled_error(self):
        assert issubclass(DevMigrationRefusedError, DatabaseRefusedError)
        assert issubclass(SchemaTooNewError, DatabaseRefusedError)

    def test_variable_unset_refuses(self, dev_code, monkeypatch, tmp_path):
        monkeypatch.delenv(ALLOW_DEV_MIGRATION_ENV, raising=False)
        db = _v17(tmp_path / "labctl.db")
        with pytest.raises(DevMigrationRefusedError):
            Database(db).initialize()
        assert _version(db) == 17

    @pytest.mark.parametrize("value", ["", os.pathsep, "/", "//", "/."])
    def test_empty_or_root_allows_nothing(self, dev_code, monkeypatch, tmp_path, value):
        monkeypatch.setenv(ALLOW_DEV_MIGRATION_ENV, value)
        db = _v17(tmp_path / "labctl.db")
        with pytest.raises(DevMigrationRefusedError):
            Database(db).initialize()
        assert _version(db) == 17

    def test_relative_entry_ignored(self, dev_code, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv(ALLOW_DEV_MIGRATION_ENV, ".")
        db = _v17(tmp_path / "labctl.db")
        with pytest.raises(DevMigrationRefusedError):
            Database(db).initialize()

    def test_symlink_in_allowed_dir_to_outside(self, dev_code, allow, tmp_path):
        prod = _v17(tmp_path / "prod" / "labctl.db")
        scratch = tmp_path / "scratch"
        scratch.mkdir()
        (scratch / "labctl.db").symlink_to(prod)
        allow(scratch)
        before = _snapshot(prod.parent)
        with pytest.raises(DevMigrationRefusedError):
            Database(scratch / "labctl.db").initialize()
        assert _snapshot(prod.parent) == before

    def test_symlinked_directory_in_allowed_dir(self, dev_code, allow, tmp_path):
        prod = _v17(tmp_path / "prod" / "labctl.db")
        scratch = tmp_path / "scratch"
        scratch.mkdir()
        (scratch / "link").symlink_to(prod.parent)
        allow(scratch)
        with pytest.raises(DevMigrationRefusedError):
            Database(scratch / "link" / "labctl.db").initialize()
        assert _version(prod) == 17

    def test_dotdot_out_of_allowed_dir(self, dev_code, allow, tmp_path):
        prod = _v17(tmp_path / "prod" / "labctl.db")
        scratch = tmp_path / "scratch"
        scratch.mkdir()
        allow(scratch)
        with pytest.raises(DevMigrationRefusedError):
            Database(scratch / ".." / "prod" / "labctl.db").initialize()
        assert _version(prod) == 17

    def test_allowed_entry_with_dotdot_names_what_it_resolves_to(
        self, dev_code, allow, tmp_path
    ):
        """An entry is normalized: other/../nothere allows nothere, not
        tmp_path, so the database beside it is still refused."""
        prod = _v17(tmp_path / "prod" / "labctl.db")
        allow(f"{tmp_path / 'other'}{os.sep}..{os.sep}nothere")
        with pytest.raises(DevMigrationRefusedError):
            Database(prod).initialize()

    def test_sibling_prefix_not_inside(self, dev_code, allow, tmp_path):
        """/x/scratch does not contain /x/scratch-prod."""
        db = _v17(tmp_path / "scratch-prod" / "labctl.db")
        allow(tmp_path / "scratch")
        with pytest.raises(DevMigrationRefusedError):
            Database(db).initialize()

    def test_hard_link_refused(self, dev_code, allow, tmp_path):
        prod = _v17(tmp_path / "prod" / "labctl.db")
        scratch = tmp_path / "scratch"
        scratch.mkdir()
        os.link(prod, scratch / "labctl.db")
        allow(scratch)
        with pytest.raises(DevMigrationRefusedError):
            Database(scratch / "labctl.db").initialize()
        assert _version(prod) == 17

    def test_existing_file_without_schema_refused(self, dev_code, allow, tmp_path):
        """Creating the schema in an existing SQLite file is a change."""
        allow(tmp_path / "scratch")
        db = tmp_path / "other.db"
        conn = sqlite3.connect(db)
        conn.execute("CREATE TABLE notes (x TEXT)")
        conn.commit()
        conn.close()
        before = db.read_bytes()
        with pytest.raises(DevMigrationRefusedError) as exc:
            Database(db).initialize()
        assert "no labctl schema" in str(exc.value)
        assert db.read_bytes() == before


class TestAllowed:
    def test_inside_allowed_dir_migrated(self, dev_code, allow, tmp_path):
        db = _v17(tmp_path / "scratch" / "labctl.db")
        allow(tmp_path / "scratch")
        Database(db).initialize()
        assert _version(db) == SCHEMA_VERSION

    def test_any_of_several_dirs(self, dev_code, allow, tmp_path):
        db = _v17(tmp_path / "b" / "labctl.db")
        allow(tmp_path / "a", tmp_path / "b")
        Database(db).initialize()
        assert _version(db) == SCHEMA_VERSION

    def test_trailing_separator(self, dev_code, monkeypatch, tmp_path):
        db = _v17(tmp_path / "scratch" / "labctl.db")
        monkeypatch.setenv(ALLOW_DEV_MIGRATION_ENV, f"{tmp_path / 'scratch'}{os.sep}")
        Database(db).initialize()
        assert _version(db) == SCHEMA_VERSION

    def test_allowed_dir_behind_a_symlink(self, dev_code, allow, tmp_path):
        """The allowed entry is resolved too: a symlink to the scratch dir
        allows the scratch dir."""
        db = _v17(tmp_path / "real" / "labctl.db")
        (tmp_path / "alias").symlink_to(tmp_path / "real")
        allow(tmp_path / "alias")
        Database(tmp_path / "alias" / "labctl.db").initialize()
        assert _version(db) == SCHEMA_VERSION

    def test_installed_code_migrates_without_variable(
        self, installed_code, monkeypatch, tmp_path
    ):
        monkeypatch.delenv(ALLOW_DEV_MIGRATION_ENV, raising=False)
        db = _v17(tmp_path / "prod" / "labctl.db")
        Database(db).initialize()
        assert _version(db) == SCHEMA_VERSION


class TestUnchanged:
    """Nothing but a schema change on an existing database is guarded."""

    def test_up_to_date_database_opens(self, dev_code, monkeypatch, tmp_path):
        db = tmp_path / "prod" / "labctl.db"
        monkeypatch.delenv(ALLOW_DEV_MIGRATION_ENV, raising=False)
        with patch.object(database_mod, "is_development_code", return_value=False):
            Database(db).initialize()
        # Now development code, no variable: current schema, so it opens.
        d = Database(db)
        d.initialize()
        with d.connect() as conn:
            conn.execute("SELECT COUNT(*) FROM sbcs").fetchone()

    def test_new_database_created(self, dev_code, monkeypatch, tmp_path):
        monkeypatch.delenv(ALLOW_DEV_MIGRATION_ENV, raising=False)
        db = tmp_path / "new" / "labctl.db"
        Database(db).initialize()
        assert _version(db) == SCHEMA_VERSION

    def test_empty_file_counts_as_new(self, dev_code, monkeypatch, tmp_path):
        monkeypatch.delenv(ALLOW_DEV_MIGRATION_ENV, raising=False)
        db = tmp_path / "labctl.db"
        db.touch()
        Database(db).initialize()
        assert _version(db) == SCHEMA_VERSION

    def test_header_only_file_counts_as_new(self, dev_code, monkeypatch, tmp_path):
        """A file holding only a header (another process's first run after
        its WAL pragma, before its schema, or one interrupted there) has no
        objects: it is a new database, not one to protect."""
        monkeypatch.delenv(ALLOW_DEV_MIGRATION_ENV, raising=False)
        db = tmp_path / "labctl.db"
        conn = sqlite3.connect(db)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.close()
        assert db.stat().st_size > 0
        Database(db).initialize()
        assert _version(db) == SCHEMA_VERSION

    def test_too_new_still_schema_too_new(self, dev_code, monkeypatch, tmp_path):
        monkeypatch.delenv(ALLOW_DEV_MIGRATION_ENV, raising=False)
        db = tmp_path / "labctl.db"
        Database(db).initialize()
        conn = sqlite3.connect(db)
        conn.execute(
            "INSERT INTO schema_version (version) VALUES (?)", (SCHEMA_VERSION + 1,)
        )
        conn.commit()
        conn.close()
        with pytest.raises(SchemaTooNewError):
            Database(db).initialize()

    def test_pytest_allows_its_base_temp(self, tmp_path):
        """conftest.py lists pytest's base temp, so the suite's migration
        tests run from a checkout without anyone setting the variable."""
        value = os.environ[ALLOW_DEV_MIGRATION_ENV]
        assert any(
            tmp_path.resolve().is_relative_to(Path(d).resolve())
            for d in value.split(os.pathsep)
        )


def _refused_config(tmp_path: Path) -> Path:
    db = _v17(tmp_path / "prod" / "labctl.db")
    config = tmp_path / "config.yaml"
    config.write_text(f'database_path: "{db}"\n')
    return config


class TestFrontEnds:
    """The refusal is a message on every surface, not a traceback."""

    def test_cli(self, dev_code, allow, tmp_path):
        from click.testing import CliRunner

        from labctl.cli import main

        allow(tmp_path / "scratch")
        config = _refused_config(tmp_path)
        result = CliRunner().invoke(main, ["-c", str(config), "list"])
        assert result.exit_code == 1
        assert "refusing to upgrade database" in result.output
        assert ALLOW_DEV_MIGRATION_ENV in result.output
        assert "Traceback" not in result.output
        assert isinstance(result.exception, SystemExit)
        assert _version(tmp_path / "prod" / "labctl.db") == 17

    def test_web(self, dev_code, allow, tmp_path):
        pytest.importorskip("flask")
        from click.testing import CliRunner

        from labctl.cli import main

        allow(tmp_path / "scratch")
        config = _refused_config(tmp_path)
        with patch("flask.Flask.run") as run:
            result = CliRunner().invoke(main, ["-c", str(config), "web", "--port", "1"])
        run.assert_not_called()
        assert result.exit_code == 1, result.output
        assert "refusing to upgrade database" in result.output
        assert "Traceback" not in result.output
        assert isinstance(result.exception, SystemExit)

    def _mcp(self, tmp_path, monkeypatch):
        pytest.importorskip("mcp")
        config = _refused_config(tmp_path)
        monkeypatch.setenv("LABCTL_CONFIG", str(config))
        monkeypatch.setenv("LABCTL_CONFIG_EXCLUSIVE", "1")
        from labctl import mcp_server

        return mcp_server

    def test_mcp_tool(self, dev_code, allow, tmp_path, monkeypatch, caplog):
        """A tool call is an error result carrying the message (the SDK
        would withhold an unexpected exception's text), logged without a
        traceback."""
        import anyio
        from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError

        allow(tmp_path / "scratch")
        mcp_server = self._mcp(tmp_path, monkeypatch)
        with pytest.raises(ToolError) as exc:
            anyio.run(mcp_server.mcp.call_tool, "list_claims", {})
        assert not isinstance(exc.value, UnexpectedToolError)
        assert "refusing to upgrade database" in str(exc.value)
        assert ALLOW_DEV_MIGRATION_ENV in str(exc.value)
        assert _version(tmp_path / "prod" / "labctl.db") == 17

    def test_mcp_tool_result_over_the_protocol_handler(
        self, dev_code, allow, tmp_path, monkeypatch, caplog
    ):
        """What the client receives: is_error with the message; the server
        logs it at INFO, with no traceback."""
        import logging

        import anyio
        from mcp.types import CallToolRequestParams

        allow(tmp_path / "scratch")
        mcp_server = self._mcp(tmp_path, monkeypatch)
        caplog.set_level(logging.INFO)
        params = CallToolRequestParams(name="list_claims", arguments={})
        result = anyio.run(mcp_server.mcp._handle_call_tool, None, params)
        assert result.is_error
        assert "refusing to upgrade database" in result.content[0].text
        assert not any(r.exc_info for r in caplog.records)

    def test_mcp_resource(self, dev_code, allow, tmp_path, monkeypatch):
        import anyio
        from mcp.server.mcpserver.exceptions import (
            ResourceError,
            UnexpectedResourceError,
        )

        allow(tmp_path / "scratch")
        mcp_server = self._mcp(tmp_path, monkeypatch)
        with pytest.raises(ResourceError) as exc:
            anyio.run(mcp_server.mcp.read_resource, "lab://sbcs")
        assert not isinstance(exc.value, UnexpectedResourceError)
        assert "refusing to upgrade database" in str(exc.value)
