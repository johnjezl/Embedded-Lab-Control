"""
Tests for scripts/dev-scratch.sh, the scratch environment helper (#113).

The script prints shell exports; each test evals them in a child shell and
resolves labctl's config there, so what is checked is what a developer's
shell would get. Nothing here names, opens or stats the production config:
the child records every file it opens and every SQLite database it
connects to (audit hooks; SQLite opens files in C, so only
``sqlite3.connect`` shows the database) and the test only compares paths.
Under pytest, conftest already keeps /etc/labctl away; the proof that the
script does is the resolved source, database and system-config paths.
"""

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "dev-scratch.sh"
PRODUCTION_PORTS = {5000, 8080}

pytestmark = pytest.mark.skipif(
    shutil.which("bash") is None or shutil.which("python3") is None,
    reason="needs bash and python3",
)

# Run in the child after the exports: load the config the way labctl does,
# run a CLI command that opens (and creates) the database, and report what
# was resolved and every file opened along the way.
_PROBE = r"""
import json, os, sys
opened, databases = [], []
def hook(event, args):
    if not args or not isinstance(args[0], (str, bytes, os.PathLike)):
        return
    if event == "open":
        opened.append(os.fsdecode(args[0]))
    elif event == "sqlite3.connect":
        databases.append(os.fsdecode(args[0]))
sys.addaudithook(hook)

from labctl.core import config as config_mod
from labctl.cli import main

config = config_mod.load_config()
try:
    main(["list"], standalone_mode=False)
except SystemExit:
    pass
print(json.dumps({
    "database_path": str(config.database_path),
    "source_path": str(config.source_path),
    "load_errors": config.load_errors,
    "system_config": str(config_mod.SYSTEM_CONFIG_FILE),
    "proxy_port_base": config.proxy.port_base,
    "serial_base_tcp_port": config.serial.base_tcp_port,
    "proxy_log_dir": str(config.proxy.log_dir),
    "dev_dir": str(config.serial.dev_dir),
    "env": {k: v for k, v in os.environ.items() if k.startswith("LABCTL_")},
    "opened": opened,
    "databases": databases,
}))
"""


def run_script(*args, env=None):
    return subprocess.run(
        ["bash", str(SCRIPT), *map(str, args)],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
    )


def probe(scratch_dir, inherited=None):
    """Eval the script's exports for ``scratch_dir`` in a child shell (whose
    environment also has ``inherited``) and run the probe there; returns
    (script stdout, probe result)."""
    exports = run_script(scratch_dir)
    assert exports.returncode == 0, exports.stderr
    shell = 'eval "$1"; exec "$2" -c "$3"'
    child = subprocess.run(
        ["bash", "-c", shell, "bash", exports.stdout, sys.executable, _PROBE],
        capture_output=True,
        text=True,
        timeout=120,
        env=dict(os.environ, **(inherited or {})),
    )
    assert child.returncode == 0, child.stderr
    return exports.stdout, json.loads(child.stdout.strip().splitlines()[-1])


def inside(path, directory):
    return Path(path).resolve().is_relative_to(Path(directory).resolve())


def test_resolved_config_stays_in_the_scratch_dir(tmp_path):
    scratch = tmp_path / "scratch"
    _, result = probe(scratch)

    assert result["source_path"] == str(scratch.resolve() / "config.yaml")
    assert result["load_errors"] == []
    assert inside(result["database_path"], scratch)
    # The CLI command really opened the scratch database: it now exists.
    assert Path(result["database_path"]).is_file()
    # The system fallback is replaced by a file in DIR that doesn't exist.
    assert inside(result["system_config"], scratch)
    assert not Path(result["system_config"]).exists()

    env = result["env"]
    assert env["LABCTL_CONFIG"] == str(scratch.resolve() / "config.yaml")
    assert env["LABCTL_CONFIG_EXCLUSIVE"] == "1"
    assert inside(env["LABCTL_DATABASE_PATH"], scratch)
    assert inside(env["LABCTL_RUNTIME_DIR"], scratch)  # #138

    # The hook saw the config being read (so the checks below aren't
    # vacuous), and nothing under /etc/labctl or the production database.
    assert env["LABCTL_CONFIG"] in result["opened"]
    assert result["databases"]
    assert all(inside(p, scratch) for p in result["databases"])
    assert not [p for p in result["opened"] if p.startswith("/etc/labctl")]
    assert not [p for p in result["opened"] if p.startswith("/var/lib/labctl")]
    assert not [p for p in result["databases"] if p.startswith("/var/lib/labctl")]

    # Web, MCP, the proxy's range and the ser2net range don't overlap, and
    # all sit in 20000-32767 (never 5000 or 8080).
    web, mcp = int(env["LABCTL_SCRATCH_WEB_PORT"]), int(env["LABCTL_SCRATCH_MCP_PORT"])
    proxy = set(range(result["proxy_port_base"], result["proxy_port_base"] + 10))
    serial = set(
        range(result["serial_base_tcp_port"], result["serial_base_tcp_port"] + 100)
    )
    used = [{web}, {mcp}, proxy, serial]
    assert sum(len(r) for r in used) == len(set().union(*used))
    assert all(20000 <= p <= 32767 for p in set().union(*used))
    assert not set().union(*used) & PRODUCTION_PORTS


def test_inherited_overrides_do_not_escape_dir(tmp_path):
    # A caller's shell with labctl overrides pointing elsewhere: the
    # script's unset/exports win, so the scratch config still applies.
    elsewhere = tmp_path / "elsewhere"
    scratch = tmp_path / "scratch"
    _, result = probe(
        scratch,
        inherited={
            "LABCTL_DATABASE_PATH": str(elsewhere / "labctl.db"),
            "LABCTL_PROXY_LOG_DIR": str(elsewhere / "logs"),
            "LABCTL_PROXY_PORT_BASE": "5000",
            "LABCTL_DEV_DIR": str(elsewhere / "dev"),
        },
    )
    assert inside(result["database_path"], scratch)
    assert inside(result["proxy_log_dir"], scratch)
    assert inside(result["dev_dir"], scratch)
    assert result["proxy_port_base"] != 5000
    assert not elsewhere.exists()


def test_allows_dev_migration_of_its_own_dir_only(tmp_path):
    """LABCTL_ALLOW_DEV_MIGRATION is exactly DIR (#112), replacing an
    inherited value, so this checkout's labctl may upgrade the scratch
    database and nothing else."""
    scratch = tmp_path / "scratch"
    elsewhere = tmp_path / "elsewhere"
    _, result = probe(scratch, inherited={"LABCTL_ALLOW_DEV_MIGRATION": str(elsewhere)})
    assert result["env"]["LABCTL_ALLOW_DEV_MIGRATION"] == str(scratch.resolve())


def test_an_old_scratch_database_is_migrated(tmp_path):
    """A scratch database left at an older schema (an earlier branch made
    it) is upgraded by this checkout's labctl in the script's environment,
    even when the caller's environment allows only somewhere else."""
    import sqlite3

    from labctl.core.database import SCHEMA_VERSION

    scratch = tmp_path / "scratch"
    assert run_script(scratch).returncode == 0
    v17 = Path(__file__).resolve().parents[1] / "fixtures" / "schema_v17.sql"
    conn = sqlite3.connect(scratch / "labctl.db")
    conn.executescript(v17.read_text())
    conn.close()

    _, result = probe(
        scratch, inherited={"LABCTL_ALLOW_DEV_MIGRATION": str(tmp_path / "other")}
    )
    assert result["databases"]
    conn = sqlite3.connect(scratch / "labctl.db")
    try:
        version = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()
    finally:
        conn.close()
    assert version[0] == SCHEMA_VERSION


def test_every_path_in_the_config_is_inside_dir(tmp_path):
    import yaml

    scratch = tmp_path / "scratch"
    assert run_script(scratch).returncode == 0
    data = yaml.safe_load((scratch / "config.yaml").read_text())
    paths = [
        data["database_path"],
        data["ser2net"]["config_file"],
        data["proxy"]["log_dir"],
        data["health"]["alert_log_path"],
        data["serial"]["dev_dir"],
    ]
    assert all(inside(p, scratch) for p in paths)


def test_default_dir_is_a_new_temporary_directory(tmp_path):
    env = dict(os.environ, TMPDIR=str(tmp_path))
    first = run_script(env=env)
    second = run_script(env=env)
    assert first.returncode == 0 and second.returncode == 0
    dirs = []
    for out in (first.stdout, second.stdout):
        line = next(x for x in out.splitlines() if "LABCTL_SCRATCH_DIR=" in x)
        dirs.append(Path(line.split("=", 1)[1]))
    assert dirs[0] != dirs[1]
    assert all(inside(d, tmp_path) and (d / "config.yaml").is_file() for d in dirs)


def test_second_run_leaves_the_dir_intact(tmp_path):
    scratch = tmp_path / "scratch"
    first, result = probe(scratch)
    files = sorted(p for p in scratch.rglob("*") if p.is_file())
    before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in files}
    assert Path(result["database_path"]) in before

    second = run_script(scratch)
    assert second.returncode == 0, second.stderr
    assert second.stdout == first
    after = sorted(p for p in scratch.rglob("*") if p.is_file())
    assert after == files
    assert {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in after} == before


def test_refuses_a_config_it_did_not_write(tmp_path):
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    foreign = "database_path: /somewhere/else.db\n"
    (scratch / "config.yaml").write_text(foreign)
    (scratch / "scratch.env").write_text("LABCTL_SCRATCH_WEB_PORT=40000\n")
    result = run_script(scratch)
    assert result.returncode != 0
    assert result.stdout == "false\n"  # eval fails closed
    assert "not written by this script" in result.stderr
    assert (scratch / "config.yaml").read_text() == foreign


def test_refuses_a_symlinked_config(tmp_path):
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    target = tmp_path / "outside.yaml"
    (scratch / "config.yaml").symlink_to(target)
    result = run_script(scratch)
    assert result.returncode != 0
    assert result.stdout == "false\n"
    assert not target.exists()


@pytest.mark.parametrize(
    "path", ["/etc/labctl", "/etc/labctl/scratch", "/var/lib/labctl"]
)
def test_refuses_the_production_directories(path):
    # Refused on the path alone, before anything is created or read.
    result = run_script(path)
    assert result.returncode != 0
    assert result.stdout == "false\n"
    assert "refusing" in result.stderr


def _make_scratch(tmp_path):
    scratch = tmp_path / "scratch"
    assert run_script(scratch).returncode == 0
    return scratch


@pytest.mark.parametrize("port", ["08080", "05000", "5000", "8080", "80", "x"])
def test_refuses_bad_ports_in_an_existing_dir(tmp_path, port):
    scratch = _make_scratch(tmp_path)
    env = scratch / "scratch.env"
    env.write_text(
        re.sub(
            r"(?m)^LABCTL_SCRATCH_WEB_PORT=.*$",
            f"LABCTL_SCRATCH_WEB_PORT={port}",
            env.read_text(),
        )
    )
    result = run_script(scratch)
    assert result.returncode != 0
    assert result.stdout == "false\n"
    assert "no valid scratch ports" in result.stderr


def test_refuses_a_config_whose_database_left_dir(tmp_path):
    scratch = _make_scratch(tmp_path)
    config = scratch / "config.yaml"
    lines = config.read_text().splitlines(keepends=True)
    edited = "".join(
        (
            'database_path: "/var/lib/labctl/labctl.db"\n'
            if line.startswith("database_path:")
            else line
        )
        for line in lines
    )
    config.write_text(edited)
    result = run_script(scratch)
    assert result.returncode != 0
    assert result.stdout == "false\n"
    assert "edited" in result.stderr


def test_refuses_a_tmpdir_in_the_production_directories():
    env = dict(os.environ, TMPDIR="/etc/labctl")
    result = run_script(env=env)
    assert result.returncode != 0
    assert result.stdout == "false\n"
    assert "refusing" in result.stderr


def test_a_refusal_stops_an_eval_chain(tmp_path):
    # `eval "$(script)" && labctl ...` must not reach labctl (and with it
    # the default config) when the script refuses.
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    (scratch / "config.yaml").write_text("database_path: /somewhere/else.db\n")
    chain = 'eval "$(bash "$1" "$2")" && echo RAN-ANYWAY'
    result = subprocess.run(
        ["bash", "-c", chain, "bash", str(SCRIPT), str(scratch)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode != 0
    assert "RAN-ANYWAY" not in result.stdout


def test_cdpath_does_not_redirect_a_relative_dir(tmp_path):
    decoy = tmp_path / "cdpath" / "scratch"
    decoy.mkdir(parents=True)
    work = tmp_path / "work"
    work.mkdir()
    result = subprocess.run(
        ["bash", str(SCRIPT), "scratch"],
        capture_output=True,
        text=True,
        timeout=60,
        cwd=work,
        env=dict(os.environ, CDPATH=str(tmp_path / "cdpath")),
    )
    assert result.returncode == 0, result.stderr
    assert (work / "scratch" / "config.yaml").is_file()
    assert list(decoy.iterdir()) == []
    assert f"LABCTL_SCRATCH_DIR={work.resolve() / 'scratch'}" in result.stdout


@pytest.mark.parametrize("via", ["home", "xdg"])
def test_refuses_the_user_labctl_config_dir(tmp_path, via):
    # ~/.config/labctl/config.yaml comes before /etc/labctl in labctl's
    # search order: a scratch config there would capture plain labctl calls.
    env = dict(os.environ)
    if via == "home":
        env.pop("XDG_CONFIG_HOME", None)
        env["HOME"] = str(tmp_path / "home")
        target = tmp_path / "home" / ".config" / "labctl"
    else:
        env["XDG_CONFIG_HOME"] = str(tmp_path / "xdg")
        target = tmp_path / "xdg" / "labctl"
    for path in (target, target / "sub"):
        result = run_script(path, env=env)
        assert result.returncode != 0
        assert result.stdout == "false\n"
        assert "config directory" in result.stderr
    assert not target.exists()
    # Also as TMPDIR, for the default directory.
    target.mkdir(parents=True)
    result = run_script(env=dict(env, TMPDIR=str(target)))
    assert result.returncode != 0
    assert list(target.iterdir()) == []


@pytest.mark.parametrize("script", ["present-but-refusing", "missing"])
def test_the_documented_form_stops_when_the_script_fails(tmp_path, script):
    # The form the docs give, s="$(...)" && eval "$s" && labctl, must stop
    # both on a refusal and when the script isn't there at all (where a
    # bare eval "$(...)" of empty output would succeed).
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    (scratch / "config.yaml").write_text("database_path: /somewhere/else.db\n")
    path = SCRIPT if script == "present-but-refusing" else tmp_path / "nope.sh"
    chain = 's="$("$1" "$2")" && eval "$s" && echo RAN-ANYWAY'
    result = subprocess.run(
        ["bash", "-c", chain, "bash", str(path), str(scratch)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode != 0
    assert "RAN-ANYWAY" not in result.stdout


@pytest.mark.parametrize("name", ["labctl.db", "labctl.db-wal", "logs", "dev"])
def test_refuses_symlinks_among_the_files_the_config_names(tmp_path, name):
    # labctl.db -> /var/lib/labctl/labctl.db would open (and migrate) the
    # production database; a stand-in target outside DIR shows it.
    outside = tmp_path / "outside"
    outside.write_bytes(b"not scratch")
    for reuse in (False, True):
        scratch = tmp_path / f"scratch-{reuse}"
        if reuse:
            assert run_script(scratch).returncode == 0
        else:
            scratch.mkdir()
        (scratch / name).symlink_to(outside)
        result = run_script(scratch)
        assert result.returncode != 0
        assert result.stdout == "false\n"
        assert "symlink" in result.stderr
    assert outside.read_bytes() == b"not scratch"


def test_refuses_a_database_already_in_a_new_dir(tmp_path):
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    (scratch / "labctl.db").write_bytes(b"a copy of something")
    result = run_script(scratch)
    assert result.returncode != 0
    assert result.stdout == "false\n"
    assert not (scratch / "config.yaml").exists()


def test_refuses_a_hard_linked_database(tmp_path):
    scratch = _make_scratch(tmp_path)
    other = tmp_path / "other.db"
    other.write_bytes(b"")
    os.link(other, scratch / "labctl.db")
    result = run_script(scratch)
    assert result.returncode != 0
    assert result.stdout == "false\n"
    assert "hard links" in result.stderr


def test_refuses_a_dir_with_a_dollar_sign(tmp_path):
    # labctl expands $VAR in database_path: the database could land
    # anywhere the variable says.
    scratch = tmp_path / "x$LABCTL_DB"
    result = run_script(scratch, env=dict(os.environ, LABCTL_DB="/../elsewhere"))
    assert result.returncode != 0
    assert result.stdout == "false\n"
    assert "would be expanded" in result.stderr
    assert not (scratch / "config.yaml").exists()


@pytest.mark.parametrize(
    "old,new",
    [
        ("  enabled: false\nproxy:", "  enabled: true\nproxy:"),  # ser2net on
        ("  port_range: 10", "  port_range: 10\n  port_base: 5500"),
        ("log_level: WARNING", "log_level: WARNING\ndatabase_path : /x.db"),
        ("health:\n  alert_log_path:", "health:\n  alert_log_path: /tmp/a\n  x:"),
    ],
)
def test_refuses_any_edit_to_a_reused_config(tmp_path, old, new):
    # Only the exact config the script writes is reused: an edit could
    # point any path or port back at production, not only database_path.
    scratch = _make_scratch(tmp_path)
    config = scratch / "config.yaml"
    text = config.read_text()
    assert old in text
    config.write_text(text.replace(old, new, 1))
    result = run_script(scratch)
    assert result.returncode != 0
    assert result.stdout == "false\n"
    assert "edited" in result.stderr
