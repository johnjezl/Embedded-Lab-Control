"""The build identity (#138, D026): changes on every install, none for a
source tree, cheap to watch."""

import os
import shutil

import pytest

from labctl import build_id


@pytest.fixture
def site(tmp_path):
    """A site-packages with labctl installed; ``install()`` reinstalls."""

    class Site:
        package = str(tmp_path / "labctl")
        info = tmp_path / "embedded_lab_control-0.3.0.dist-info"
        seconds = 1_797_000_000

        def install(self, text="labctl/__init__.py,sha256=a,1\n", version="0.3.0"):
            shutil.rmtree(self.info, ignore_errors=True)
            self.info = tmp_path / f"embedded_lab_control-{version}.dist-info"
            self.info.mkdir()
            (self.info / "RECORD").write_text(text)
            self.seconds += 60
            os.utime(self.info / "RECORD", (self.seconds, self.seconds))
            return build_id.installed_build(self.package)

    (tmp_path / "labctl").mkdir()
    return Site()


def test_every_install_is_a_new_build(site):
    first = site.install()
    assert build_id.BUILD_ID.fullmatch(first)
    assert build_id.installed_build(site.package) == first  # stable
    again = site.install()  # the same files, installed again
    assert again != first and again[-12:] == first[-12:]
    assert site.install("other") != again
    assert site.install(version="0.4.0") not in (first, again)


def test_no_install_no_build(site, tmp_path):
    assert build_id.installed_build(site.package) is None
    # setuptools' metadata in a source tree; another distribution's.
    (tmp_path / "embedded_lab_control.egg-info").mkdir()
    (tmp_path / "click-8.0.dist-info").mkdir()
    (tmp_path / "click-8.0.dist-info" / "RECORD").write_text("x")
    assert build_id.installed_build(site.package) is None
    assert build_id.installed_build("/nonexistent/labctl") is None
    assert build_id.installed_build("/a\ud800/labctl") is None


def test_this_source_tree_has_no_build():
    if build_id.installed_build() is None:
        assert build_id.LOADED is None
    assert build_id.BuildWatch(None).newer_build() is None


@pytest.mark.parametrize("name", ["site-packages", "dist-packages"])
def test_started_in_the_middle_of_an_install(tmp_path, name):
    """The code is there, RECORD isn't yet: not a source tree, which would
    never be told about any later update."""
    package = tmp_path / name / "labctl"
    info = tmp_path / name / "embedded_lab_control-0.3.0.dist-info"
    info.mkdir(parents=True)
    package.mkdir()
    loaded = build_id.build_to_load(str(package))
    assert loaded == build_id.MID_INSTALL
    assert build_id.BUILD_ID.fullmatch(loaded)  # `mcp ps` believes it
    watch = build_id.BuildWatch(loaded, str(package), interval=0)
    assert watch.newer_build() is None  # still under way
    (info / "RECORD").write_text("x")
    done = build_id.installed_build(str(package))
    assert watch.newer_build() == done
    assert build_id.build_to_load(str(package)) == done


def test_source_tree_is_not_an_install_under_way(site):
    assert build_id.build_to_load(site.package) is None


def test_newest_install_wins(site, tmp_path):
    """An install cut short can leave two .dist-info directories."""
    site.install()
    old = tmp_path / "embedded_lab_control-0.2.0.dist-info"
    old.mkdir()
    (old / "RECORD").write_text("old")
    os.utime(old / "RECORD", (1, 1))
    assert not build_id.installed_build(site.package).startswith("1970")


@pytest.mark.parametrize("kind", ["fifo", "symlink", "directory", "huge", "future"])
def test_odd_record_is_no_build(site, kind, tmp_path, monkeypatch):
    site.install()
    record = site.info / "RECORD"
    record.unlink()
    if kind == "fifo":
        os.mkfifo(record)  # must not block
    elif kind == "symlink":
        (tmp_path / "target").write_text("x")
        record.symlink_to(tmp_path / "target")
    elif kind == "directory":
        record.mkdir()
    elif kind == "future":
        monkeypatch.undo()
        record.write_text("x")
        far = 270_000_000_000  # past the year 9999
        os.utime(record, (far, far))
        if record.stat().st_mtime != far:
            pytest.skip("this filesystem can't store the time")
    else:
        monkeypatch.setattr(build_id, "_MAX_RECORD_BYTES", 10)
        record.write_text("x" * 11)
    assert build_id.installed_build(site.package) is None


class TestWatch:
    @pytest.fixture
    def watch(self, site):
        site.now = 100.0
        loaded = site.install()
        site.watch = build_id.BuildWatch(
            loaded, site.package, interval=5, clock=lambda: site.now
        )
        return site

    def test_notices_a_new_install(self, watch):
        assert watch.watch.newer_build() is None
        new = watch.install()
        watch.now += 5
        assert watch.watch.newer_build() == new

    def test_looks_at_most_every_interval(self, watch, monkeypatch):
        calls = []
        real = build_id.installed_build
        monkeypatch.setattr(
            build_id, "installed_build", lambda d: calls.append(d) or real(d)
        )
        for _ in range(50):
            watch.now += 0.1
            watch.watch.newer_build()
        assert len(calls) == 1
        watch.now += 5
        watch.watch.newer_build()
        assert len(calls) == 2

    def test_install_under_way_is_not_news(self, watch):
        shutil.rmtree(watch.info)
        assert watch.watch.newer_build() is None
        new = watch.install()
        watch.now += 5
        assert watch.watch.newer_build() == new
