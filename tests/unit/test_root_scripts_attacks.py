"""What install-services.sh and update.sh (run as root) do about files planted
in /var/lib/labctl, or swapped there while they run, by a compromised labctl
user (#19).

The scripts themselves are never run: each test runs one block of a script,
as the test's user, with every path in a temporary directory, `chown` of the
/etc side stubbed out and labctl:labctl replaced by the test's own user."""

import grp
import os
import pwd
import re
import shlex
import stat
import subprocess
import sys
import venv
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
UPDATE_SH = ROOT / "scripts" / "update.sh"
INSTALL_SH = ROOT / "scripts" / "install-services.sh"
USER = pwd.getpwuid(os.getuid()).pw_name
GROUP = grp.getgrgid(os.getgid()).gr_name
CONFIG = "mcp:\n  allowed_read_paths: [/srv/images]\n"

UPDATE_PRECHECK = (UPDATE_SH, "for rel in .config .config/labctl", "# 1. Reinstall")
UPDATE_STEP_3 = (UPDATE_SH, 'echo "[+] Checking shared config..."', "# 3c. ")
INSTALL_STEP_3 = (INSTALL_SH, 'mkdir -p "$LABCTL_HOME"', "# 4. Set up udev")
INSTALL_END = (INSTALL_SH, "CONFIG_CMP=", "# Show status")


class Host:
    """A labctl home and /etc/labctl in a temporary directory."""

    def __init__(self, tmp: Path):
        self.tmp = tmp
        self.home = tmp / "home"
        self.etc = tmp / "etc-labctl"
        self.service = self.home / ".config" / "labctl" / "config.yaml"
        self.system = self.etc / "config.yaml"
        self.victim = tmp / "victim"
        self.victim.write_text("root's secret\n")
        self.victim.chmod(0o600)
        self.hook = tmp / "hook"
        self.python = sys.executable
        self.umask = "022"
        self.home.mkdir()

    def installed(self):
        self.service.parent.mkdir(parents=True)
        self.etc.mkdir()
        for path in (self.service, self.system):
            path.write_text(CONFIG)
        return self

    def swap_before(self, pattern: str, kind: str):
        """Replace the service config just before the Python call whose
        arguments match ``pattern``: after every earlier check."""
        path = shlex.quote(str(self.service))
        plant = {
            "fifo": f"mkfifo {path}",
            "symlink": f"ln -s {shlex.quote(str(self.victim))} {path}",
            "hard link": f"ln {shlex.quote(str(self.victim))} {path}",
        }[kind]
        self.hook.write_text(
            f'case "$*" in {pattern}) rm -f {path}; {plant}; touch {self.hook}.ran;;'
            " esac\n"
        )

    @property
    def swapped(self) -> bool:
        return Path(f"{self.hook}.ran").exists()

    def run(self, block) -> subprocess.CompletedProcess:
        script, start, end = block
        text = script.read_text()
        text = text[text.index(start) :]
        text = text[: text.index(end)]
        assert not re.search(
            r"/etc/(?!labctl)[a-z]|systemctl|sudo ", text
        ), "unsafe block"
        text = text.replace(" labctl labctl", f" {USER} {GROUP}")
        python = self.tmp / "venv" / "bin" / "python"
        python.parent.mkdir(parents=True, exist_ok=True)
        self.hook.touch()
        python.write_text(f'#!/bin/bash\n. {self.hook}\nexec {self.python} "$@"\n')
        python.chmod(0o755)
        setup = "\n".join(
            [
                "set -e",
                f"umask {self.umask}",
                "cd /",
                "chown() { :; }",
                f"LABCTL_HOME={self.home}",
                f"LABCTL_CONFIG={self.home}/.config/labctl",
                f"SERVICE_CONFIG_FILE={self.service}",
                f"SYSTEM_CONFIG_DIR={self.etc}",
                f"SYSTEM_CONFIG_FILE={self.system}",
                f"LABCTL_VENV={self.tmp}/venv",
                f"PROJECT_DIR={ROOT}",
                'ADMIN_FILES=("$LABCTL_VENV/bin/python" -I -m labctl.core.admin_files)',
            ]
        )
        # A FIFO opened by path would hang: the timeout is the failure.
        return subprocess.run(
            ["bash", "-c", f"{setup}\n{text}\necho reached-the-end\n"],
            capture_output=True,
            text=True,
            timeout=60,
        )


@pytest.fixture
def host(tmp_path):
    return Host(tmp_path)


def assert_victim_untouched(host):
    assert host.victim.read_text() == "root's secret\n"
    assert stat.S_IMODE(host.victim.stat().st_mode) == 0o600


class TestNormalRuns:
    def test_update_precheck(self, host):
        result = host.installed().run(UPDATE_PRECHECK)
        assert (result.stdout, result.stderr) == ("reached-the-end\n", "")

    def test_update_precheck_without_a_service_config(self, host):
        host.installed().service.unlink()
        result = host.run(UPDATE_PRECHECK)
        assert (result.stdout, result.stderr) == ("reached-the-end\n", "")

    def test_update_precheck_without_a_system_config(self, host):
        host.installed().system.unlink()
        result = host.run(UPDATE_PRECHECK)
        assert (result.stdout, result.stderr) == ("reached-the-end\n", "")

    def test_update_precheck_drift(self, host):
        host.installed().service.write_text("log_level: DEBUG\n")
        result = host.run(UPDATE_PRECHECK)
        assert result.returncode == 1
        assert result.stdout == (
            f"Error: {host.system} differs from {host.service}.\n"
            "Sync the files intentionally, then rerun scripts/update.sh.\n"
        )

    def test_update_precheck_bad_config_named(self, host):
        host.installed()
        for path in (host.system, host.service):
            path.write_text("auth: [unclosed\n")
        host.system.unlink()  # so that the service copy is the one reported
        result = host.run(UPDATE_PRECHECK)
        assert result.returncode == 1
        assert f"Error: {host.service} doesn't load; fix it" in result.stdout
        assert "/proc/self" not in result.stdout

    def test_update_precheck_unreadable_config_stops(self, host):
        """The only config can't be opened: stop before installing."""
        host.installed().system.unlink()
        host.service.chmod(0)
        result = host.run(UPDATE_PRECHECK)
        assert result.returncode == 1
        assert f"Error: {host.service} doesn't load; fix it" in result.stdout
        assert "Permission denied" in result.stdout

    def test_update_step_3(self, host):
        result = host.installed().run(UPDATE_STEP_3)
        assert result.returncode == 0, result.stderr
        assert result.stderr == ""
        assert "[ok] Shared config permissions repaired" in result.stdout
        for path in (host.system, host.service):
            assert f"{path}:allowed_write_paths" in result.stdout
            assert f"{path}:allowed_read_paths" not in result.stdout

    def test_update_step_3_drift(self, host):
        host.installed().service.write_text("log_level: DEBUG\n")
        result = host.run(UPDATE_STEP_3)
        assert result.returncode == 1
        assert "[!!] Shared config drift detected:" in result.stdout

    def test_update_step_3_seeds_the_system_config(self, host):
        host.installed().system.unlink()
        result = host.run(UPDATE_STEP_3)
        assert result.returncode == 0, result.stderr
        assert host.system.read_text() == CONFIG

    @pytest.mark.parametrize("drift", [False, True])
    def test_update_precheck_from_an_older_release(self, host, drift):
        """The installed venv has PyYAML but none of this release's modules
        (here no labctl at all): the precheck uses only the checkout's."""
        host.installed()
        if drift:
            host.service.write_text("log_level: DEBUG\n")
        old = host.tmp / "old-venv"
        venv.create(old, with_pip=False)
        site = next(old.glob("lib/python*/site-packages"))
        (site / "yaml").symlink_to(Path(yaml.__file__).parent)
        host.python = old / "bin" / "python"
        probe = [host.python, "-I", "-c", "import yaml, labctl"]
        failed = subprocess.run(probe, capture_output=True, text=True)
        assert "No module named 'labctl'" in failed.stderr
        result = host.run(UPDATE_PRECHECK)
        assert result.stderr == ""
        if drift:
            assert f"{host.system} differs from {host.service}" in result.stdout
        else:
            assert result.stdout == "reached-the-end\n"

    @pytest.mark.parametrize("umask,mode", [("077", 0o700), ("002", 0o775)])
    def test_first_install_follows_the_umask(self, host, umask, mode):
        host.umask = umask
        assert host.run(INSTALL_STEP_3).returncode == 0
        for path in (host.home / ".config", host.service.parent):
            assert stat.S_IMODE(path.stat().st_mode) == mode

    def test_first_install(self, host):
        result = host.run(INSTALL_STEP_3)
        assert result.returncode == 0, result.stderr + result.stdout
        assert "[!!]" not in result.stdout and result.stderr == ""
        for path in (host.home / ".config", host.service.parent):
            assert stat.S_IMODE(path.stat().st_mode) == 0o755
        assert stat.S_IMODE(host.service.stat().st_mode) == 0o640
        assert host.system.read_bytes() == host.service.read_bytes()
        assert host.run(INSTALL_END).stdout == "reached-the-end\n"

    def test_reinstall_keeps_config_and_directory_modes(self, host):
        host.installed()
        (host.home / ".config").chmod(0o700)
        result = host.run(INSTALL_STEP_3)
        assert result.returncode == 0, result.stderr + result.stdout
        assert "config.yaml already exists, skipping" in result.stdout
        assert host.service.read_text() == CONFIG
        assert stat.S_IMODE((host.home / ".config").stat().st_mode) == 0o700

    def test_install_reports_differing_configs(self, host):
        host.installed().service.write_text("log_level: DEBUG\n")
        result = host.run(INSTALL_END)
        assert result.returncode == 0
        assert f"[!] {host.service} and {host.system} differ\n" in result.stdout


class TestAttacks:
    def test_install_symlinked_config_dir(self, host):
        """Nothing is created where a planted .config leads."""
        elsewhere = host.tmp / "elsewhere"
        elsewhere.mkdir()
        (host.home / ".config").symlink_to(elsewhere)
        result = host.run(INSTALL_STEP_3)
        assert result.returncode == 1
        assert f"Can't use {host.home}/.config: replace it" in result.stdout
        assert list(elsewhere.iterdir()) == []

    def test_install_planted_hard_link(self, host):
        """Named and left alone; the install goes on. (That its owner isn't
        changed needs root: test_admin_files.TestChownTree covers it.)"""
        host.installed()
        (host.home / "images").mkdir()
        os.link(host.victim, host.home / "images" / "x")
        result = host.run(INSTALL_STEP_3)
        assert result.returncode == 0, result.stderr + result.stdout
        assert f"[!!] Owner not changed: {host.home}/images/x: more" in result.stdout
        assert_victim_untouched(host)

    def test_install_has_no_recursive_chown(self):
        text = INSTALL_SH.read_text()
        assert not re.search(r"^\s*(chown|chmod) -R", text, flags=re.M)

    @pytest.mark.parametrize("script", [INSTALL_SH, UPDATE_SH], ids=lambda p: p.name)
    def test_no_cmp_by_path(self, script):
        assert not re.search(r"(^|[^\w-])cmp -s", script.read_text())

    @pytest.mark.parametrize("kind", ["fifo", "symlink", "hard link"])
    @pytest.mark.parametrize(
        "block,call",
        [
            (UPDATE_PRECHECK, "*' cmp '*"),
            (UPDATE_PRECHECK, "*' checked'"),
            (UPDATE_STEP_3, "*' cmp '*"),
            (UPDATE_STEP_3, "*' secure '*"),
        ],
        ids=["precheck-cmp", "precheck-load", "step3-cmp", "step3-secure"],
    )
    def test_update_config_swapped_between_check_and_use(self, host, block, call, kind):
        host.installed().swap_before(call, kind)
        result = host.run(block)
        assert host.swapped
        assert result.returncode != 0
        assert "refusing: " in result.stdout + result.stderr
        assert "secret" not in result.stdout + result.stderr
        assert_victim_untouched(host)

    @pytest.mark.parametrize("kind", ["fifo", "symlink", "hard link"])
    def test_update_config_swapped_before_the_allowlist_read(self, host, kind):
        """The step only prints advice, so the update goes on: the refused
        copy's keys show as missing, whatever the file it led to holds."""
        host.installed()
        host.victim.write_text(CONFIG)
        host.swap_before(f"*{host.service}' allowed_read_paths '*", kind)
        result = host.run(UPDATE_STEP_3)
        assert result.returncode == 0, result.stderr
        assert host.swapped
        assert f"{host.service}:allowed_read_paths" in result.stdout
        assert f"{host.system}:allowed_read_paths" not in result.stdout

    @pytest.mark.parametrize("kind", ["fifo", "symlink", "hard link"])
    def test_install_config_swapped_before_the_comparison(self, host, kind):
        host.installed().swap_before("*' cmp '*", kind)
        result = host.run(INSTALL_END)
        assert host.swapped
        assert result.returncode == 0
        assert "[!!] refusing: " in result.stdout
