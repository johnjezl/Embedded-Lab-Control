"""
Tests for scripts/dev-scratch.sh, the scratch environment helper (#113).

The script prints shell exports; each test evals them in a child shell and
resolves labctl's config there, so what is checked is what a developer's
shell would get. Nothing here names, opens or stats the production config:
the child records every file it opens (an audit hook) and the test only
compares those paths.
"""

import json
import os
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
opened = []
def hook(event, args):
    if event == "open" and args and isinstance(args[0], (str, bytes, os.PathLike)):
        opened.append(os.fsdecode(args[0]))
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
    "env": {k: v for k, v in os.environ.items() if k.startswith("LABCTL_")},
    "opened": opened,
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


def probe(scratch_dir):
    """Eval the script's exports for ``scratch_dir`` in a child shell and
    run the probe there; returns (script stdout, probe result)."""
    exports = run_script(scratch_dir)
    assert exports.returncode == 0, exports.stderr
    shell = 'eval "$1"; exec "$2" -c "$3"'
    child = subprocess.run(
        ["bash", "-c", shell, "bash", exports.stdout, sys.executable, _PROBE],
        capture_output=True,
        text=True,
        timeout=120,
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

    # The hook saw the config being read (so the checks below aren't
    # vacuous), and nothing under /etc/labctl or the production database.
    assert env["LABCTL_CONFIG"] in result["opened"]
    assert not [p for p in result["opened"] if p.startswith("/etc/labctl")]
    assert not [p for p in result["opened"] if p.startswith("/var/lib/labctl")]

    ports = {
        int(env["LABCTL_SCRATCH_WEB_PORT"]),
        int(env["LABCTL_SCRATCH_MCP_PORT"]),
        result["proxy_port_base"],
        result["serial_base_tcp_port"],
    }
    assert len(ports) == 4
    assert not ports & PRODUCTION_PORTS
    assert all(p >= 1024 for p in ports)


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
    assert result.stdout == ""  # nothing to eval
    assert "not written by this script" in result.stderr
    assert (scratch / "config.yaml").read_text() == foreign


def test_refuses_a_symlinked_config(tmp_path):
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    target = tmp_path / "outside.yaml"
    (scratch / "config.yaml").symlink_to(target)
    result = run_script(scratch)
    assert result.returncode != 0
    assert result.stdout == ""
    assert not target.exists()


@pytest.mark.parametrize(
    "path", ["/etc/labctl", "/etc/labctl/scratch", "/var/lib/labctl"]
)
def test_refuses_the_production_directories(path):
    # Refused on the path alone, before anything is created or read.
    result = run_script(path)
    assert result.returncode != 0
    assert result.stdout == ""
    assert "refusing" in result.stderr
