"""One power cycle of an outlet at a time, across processes (#38, D036)."""

from __future__ import annotations

import logging
import os
import subprocess
import sys
from pathlib import Path

import pytest

from labctl.power import outlet_lock as module
from labctl.power.outlet_lock import OutletLocked, outlet_lock

A1 = ("tasmota", "10.0.0.5", 1)
A2 = ("tasmota", "10.0.0.5", 2)
WHOLE = ("tasmota", "10.0.0.5", 0)
B1 = ("tasmota", "10.0.0.6", 1)

HOLD = """
import sys
from labctl.power.outlet_lock import outlet_lock
with outlet_lock(("tasmota", "10.0.0.5", 1)):
    print("held", flush=True)
    sys.stdin.read()
"""


@pytest.fixture
def run_dir(tmp_path, monkeypatch):
    path = tmp_path / "run"
    monkeypatch.setenv("LABCTL_RUNTIME_DIR", str(path))
    return path


@pytest.fixture
def no_override(tmp_path, monkeypatch):
    """Without LABCTL_RUNTIME_DIR; neither directory exists yet."""
    monkeypatch.delenv("LABCTL_RUNTIME_DIR")
    monkeypatch.setattr(module, "SHARED_DIR", str(tmp_path / "shared"))
    monkeypatch.setattr(module, "USER_RUNTIME", str(tmp_path / "user-{uid}"))
    return tmp_path


def _locked(key) -> bool:
    try:
        with outlet_lock(key):
            return False
    except OutletLocked:
        return True


class TestExclusion:
    @pytest.mark.parametrize(
        "held,other,excluded",
        [
            (A1, A1, True),
            (A1, A2, False),
            (A1, B1, False),
            (A1, WHOLE, True),
            (WHOLE, A1, True),
            (WHOLE, WHOLE, True),
            (WHOLE, B1, False),
        ],
    )
    def test_same_outlet_or_its_whole_device(self, run_dir, held, other, excluded):
        with outlet_lock(held):
            assert _locked(other) is excluded
        assert not _locked(other)

    def test_a_refusal_leaves_nothing_locked(self, run_dir):
        with outlet_lock(A1):
            assert _locked(A1)
            assert _locked(WHOLE)
        assert not _locked(WHOLE)

    def test_released_when_the_cycle_fails(self, run_dir):
        with pytest.raises(RuntimeError):
            with outlet_lock(A1):
                raise RuntimeError("plug gone")
        assert not _locked(A1)

    @pytest.mark.parametrize("end", ["finish", "kill"])
    def test_another_process(self, run_dir, end):
        other = subprocess.Popen(
            [sys.executable, "-c", HOLD],
            env={**os.environ, "LABCTL_RUNTIME_DIR": str(run_dir)},
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        try:
            assert other.stdout.readline() == "held\n"
            assert _locked(A1)
            assert not _locked(A2)
            if end == "kill":
                other.kill()
        finally:
            other.communicate(timeout=30)
        assert not _locked(A1)


class TestDirectory:
    def test_override(self, run_dir):
        with outlet_lock(A1):
            assert len(list(run_dir.iterdir())) == 2

    def test_shared_directory_first(self, no_override):
        (no_override / "shared").mkdir()
        with outlet_lock(A1):
            assert len(list((no_override / "shared").iterdir())) == 2
        assert not (no_override / f"user-{os.geteuid()}").exists()

    def test_the_users_own_otherwise(self, no_override):
        own = no_override / f"user-{os.geteuid()}" / "labctl"
        with outlet_lock(A1):
            assert len(list(own.iterdir())) == 2
        assert own.stat().st_mode & 0o777 == 0o700

    def test_files_are_readable_by_other_users(self, run_dir):
        """Whatever the creator's umask: another user has to open them."""
        old = os.umask(0o077)
        try:
            with outlet_lock(A1):
                pass
        finally:
            os.umask(old)
        assert {p.stat().st_mode & 0o777 for p in run_dir.iterdir()} == {0o644}

    def test_never_there_unreadable(self, run_dir, monkeypatch):
        """Another user who finds a file it can't open goes ahead without
        the lock: a file has its mode before it has its name."""
        seen = []
        real = os.fchmod

        def fchmod(fd, mode):
            seen.append(sorted(p.name for p in run_dir.glob("outlet-*")))
            real(fd, mode)

        monkeypatch.setattr(module.os, "fchmod", fchmod)
        with outlet_lock(A1):
            pass
        assert [len(names) for names in seen] == [0, 1]  # device, then outlet
        assert not list(run_dir.glob("new-*"))

    def test_two_processes_make_a_file_at_once(self, run_dir, monkeypatch):
        """Both use the file that got the name."""
        real = os.link

        def link(src, dst):
            monkeypatch.setattr(module.os, "link", real)
            with open(dst, "x"):  # the other was first
                pass
            real(src, dst)

        monkeypatch.setattr(module.os, "link", link)
        with outlet_lock(A1):
            assert _locked(A1)
        assert not list(run_dir.glob("new-*"))

    def test_a_file_of_another_user_is_enough(self, run_dir, monkeypatch):
        """Locking needs no write access to a file or its directory."""
        with outlet_lock(A1):
            pass
        real = os.open

        def read_only(path, flags, *args, **kwargs):
            assert not flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT)
            return real(path, flags, *args, **kwargs)

        monkeypatch.setattr(module.os, "open", read_only)
        with outlet_lock(A1):
            assert _locked(A1)


class TestWithoutALock:
    def _goes_ahead(self, caplog):
        done = False
        with caplog.at_level(logging.WARNING, logger=module.__name__):
            with outlet_lock(A1):
                done = True
        assert done
        assert "No lock for the power outlet 10.0.0.5 [1]" in caplog.text

    def test_directory_cannot_be_made(self, tmp_path, monkeypatch, caplog):
        (tmp_path / "file").write_text("")
        monkeypatch.setenv("LABCTL_RUNTIME_DIR", str(tmp_path / "file" / "run"))
        self._goes_ahead(caplog)

    def test_file_cannot_be_opened(self, run_dir, monkeypatch, caplog):
        def refuse(*a, **kw):
            raise PermissionError(13, "Permission denied")

        monkeypatch.setattr(module.os, "open", refuse)
        self._goes_ahead(caplog)

    def test_filesystem_without_locks(self, run_dir, monkeypatch, caplog):
        def refuse(*a):
            raise OSError(95, "Operation not supported")

        monkeypatch.setattr(module.fcntl, "flock", refuse)
        self._goes_ahead(caplog)

    def test_symlink_is_not_followed(self, run_dir, tmp_path, caplog):
        with outlet_lock(A1):
            names = [p.name for p in run_dir.iterdir()]
        target = tmp_path / "target"
        for name in names:
            (run_dir / name).unlink()
            (run_dir / name).symlink_to(target)
        self._goes_ahead(caplog)
        assert not target.exists()


class TestInstalled:
    ROOT = Path(__file__).resolve().parents[2]

    def test_tmpfiles_makes_the_shared_directory(self):
        conf = (self.ROOT / "config" / "tmpfiles.d" / "labctl.conf").read_text()
        assert f"d {module.SHARED_DIR} 2775 labctl labctl -" in conf.splitlines()

    @pytest.mark.parametrize("script", ["install-services.sh", "update.sh"])
    def test_scripts_make_it_before_the_services_start(self, script):
        """And before update.sh stops labctl-mcp: a failure only warns, but
        nothing may come between that stop and the restart."""
        lines = (self.ROOT / "scripts" / script).read_text().splitlines()
        create = "    systemd-tmpfiles --create /etc/tmpfiles.d/labctl.conf; } ||"
        services = [
            i
            for i, line in enumerate(lines)
            if line.strip().startswith(
                ("systemctl start", "systemctl restart", "systemctl stop")
            )
        ]
        assert services and lines.index(create) < min(services)

    @pytest.mark.parametrize("unit", ["web", "mcp"])
    def test_services_may_write_it(self, unit):
        """The units have ProtectSystem=strict. The "-": a host without the
        directory must still start them."""
        path = self.ROOT / "config" / "systemd" / f"labctl-{unit}.service"
        lines = path.read_text().splitlines()
        assert f"ReadWritePaths=-{module.SHARED_DIR}" in lines
