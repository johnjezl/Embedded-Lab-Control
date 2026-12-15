"""labctl skill install / list / uninstall (#56)."""

import json
import os
import re
from pathlib import Path

import pytest
from click.testing import CliRunner

from labctl import claude_skills
from labctl.cli import main

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "home"
    h.mkdir()
    monkeypatch.setenv("HOME", str(h))
    return h


@pytest.fixture
def proj(tmp_path):
    p = tmp_path / "proj"
    p.mkdir()
    return p


def _edited() -> str:
    """labctl's skill edited by hand, keeping the marker line."""
    return claude_skills.text("deploy-and-test").decode() + "\nmy note\n"


def _run(*args):
    return CliRunner().invoke(main, ["skill", *args])


class TestBundled:
    def test_deploy_and_test_is_bundled(self):
        assert "deploy-and-test" in claude_skills.bundled()
        assert claude_skills.text("deploy-and-test").startswith(b"---\nname:")

    def test_unknown_skill(self):
        with pytest.raises(claude_skills.SkillError, match="no bundled skill"):
            claude_skills.text("nope")

    def test_shipped_in_the_wheel(self):
        """package-data carries every bundled SKILL.md into the wheel."""
        pyproject = (ROOT / "pyproject.toml").read_text()
        section = pyproject.split("[tool.setuptools.package-data]", 1)[1]
        assert '"skills/*/SKILL.md"' in section.split("\n[", 1)[0]
        pkg = ROOT / "src" / "labctl"
        shipped = {p.parent.name for p in pkg.glob("skills/*/SKILL.md")}
        assert shipped == set(claude_skills.bundled())


class TestInstall:
    def test_install_unchanged_force(self, proj, home):
        out = claude_skills.install("deploy-and-test", project=proj)
        path = proj / ".claude" / "skills" / "deploy-and-test" / "SKILL.md"
        assert (out.status, out.path.resolve()) == ("installed", path.resolve())
        assert path.read_bytes() == claude_skills.text("deploy-and-test")
        assert claude_skills.install("deploy-and-test", project=proj).status == (
            "unchanged"
        )
        path.write_text(_edited())
        with pytest.raises(claude_skills.SkillError, match="--force"):
            claude_skills.install("deploy-and-test", project=proj)
        assert path.read_text() == _edited()
        out = claude_skills.install("deploy-and-test", project=proj, force=True)
        assert out.status == "updated"
        assert path.read_bytes() == claude_skills.text("deploy-and-test")
        assert not [p for p in path.parent.iterdir() if p.name.endswith(".tmp")]

    def test_user_install(self, home):
        out = claude_skills.install("deploy-and-test", user=True)
        assert (
            out.path.resolve()
            == (home / ".claude" / "skills" / "deploy-and-test" / "SKILL.md").resolve()
        )

    def test_symlinked_claude_dir_is_followed(self, home, tmp_path):
        """~/.claude kept in a dotfiles repository and symlinked in."""
        dotfiles = tmp_path / "dotfiles" / "claude"
        dotfiles.mkdir(parents=True)
        os.symlink(dotfiles, home / ".claude")
        claude_skills.install("deploy-and-test", user=True)
        assert (dotfiles / "skills" / "deploy-and-test" / "SKILL.md").exists()
        assert claude_skills.status("deploy-and-test", user=True) == "current"

    def test_symlinked_skill_dir_refused(self, proj, tmp_path):
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        (proj / ".claude" / "skills").mkdir(parents=True)
        os.symlink(elsewhere, proj / ".claude" / "skills" / "deploy-and-test")
        with pytest.raises(claude_skills.SkillError, match="symlink"):
            claude_skills.install("deploy-and-test", project=proj)
        assert list(elsewhere.iterdir()) == []

    def test_missing_project_dir_refused(self, tmp_path):
        missing = tmp_path / "typo" / "proj"
        with pytest.raises(claude_skills.SkillError, match="does not exist"):
            claude_skills.install("deploy-and-test", project=missing)
        assert not (tmp_path / "typo").exists()

    def test_first_install_never_overwrites(self, proj, monkeypatch):
        """A SKILL.md that appears between the check and the write is not
        overwritten without --force."""
        real = claude_skills._read_existing

        def appears(dir_fd, where):
            value = real(dir_fd, where)
            fd = os.open("SKILL.md", os.O_WRONLY | os.O_CREAT, 0o644, dir_fd=dir_fd)
            os.write(fd, b"someone else's")
            os.close(fd)
            return value

        monkeypatch.setattr(claude_skills, "_read_existing", appears)
        with pytest.raises(claude_skills.SkillError, match="appeared"):
            claude_skills.install("deploy-and-test", project=proj)
        path = proj / ".claude/skills/deploy-and-test/SKILL.md"
        assert path.read_bytes() == b"someone else's"
        assert [p.name for p in path.parent.iterdir()] == ["SKILL.md"]

    def test_unreadable_status_and_full_path_errors(self, proj):
        out = claude_skills.install("deploy-and-test", project=proj)
        out.path.chmod(0)
        try:
            if os.access(out.path, os.R_OK):
                pytest.skip("running as root")
            assert claude_skills.status("deploy-and-test", project=proj).startswith(
                "unreadable"
            )
        finally:
            out.path.chmod(0o644)
        ro = proj / "ro"
        ro.mkdir()
        ro.chmod(0o555)
        try:
            with pytest.raises(claude_skills.SkillError, match=str(ro)):
                claude_skills.install("deploy-and-test", project=ro)
        finally:
            ro.chmod(0o755)

    def test_symlinked_skill_file_not_written_through(self, proj, tmp_path):
        victim = tmp_path / "victim"
        victim.write_text("keep")
        d = proj / ".claude" / "skills" / "deploy-and-test"
        d.mkdir(parents=True)
        os.symlink(victim, d / "SKILL.md")
        with pytest.raises(claude_skills.SkillError, match="not a regular file"):
            claude_skills.install("deploy-and-test", project=proj, force=True)
        assert victim.read_text() == "keep"

    def test_written_with_the_umask(self, proj):
        old = os.umask(0o077)
        try:
            out = claude_skills.install("deploy-and-test", project=proj)
        finally:
            os.umask(old)
        assert oct(out.path.stat().st_mode & 0o777) == oct(0o600)


class TestRound2:
    def test_symlinked_skill_file_named_in_the_error(self, proj, tmp_path):
        d = proj / ".claude" / "skills" / "deploy-and-test"
        d.mkdir(parents=True)
        os.symlink(tmp_path / "x", d / "SKILL.md")
        with pytest.raises(claude_skills.SkillError, match=str(d / "SKILL.md")):
            claude_skills.install("deploy-and-test", project=proj, force=True)

    def test_project_path_that_is_a_file(self, tmp_path):
        f = tmp_path / "file"
        f.write_text("")
        with pytest.raises(claude_skills.SkillError, match="is not a directory"):
            claude_skills.install("deploy-and-test", project=f)

    def test_no_hard_links_falls_back_to_rename(self, proj, monkeypatch):
        def no_links(*a, **k):
            raise OSError(1, "Operation not permitted")  # EPERM, as on vfat

        monkeypatch.setattr(claude_skills.os, "link", no_links)
        out = claude_skills.install("deploy-and-test", project=proj)
        assert out.status == "installed"
        assert out.path.read_bytes() == claude_skills.text("deploy-and-test")
        assert [p.name for p in out.path.parent.iterdir()] == ["SKILL.md"]

    def test_dangling_deploy_config_symlink_refused(self, proj):
        (proj / ".claude").mkdir()
        os.symlink("missing.json", proj / ".claude" / "deploy-config.json")
        with pytest.raises(claude_skills.SkillError, match="not a regular file"):
            claude_skills.write_deploy_config_template(proj)

    def test_cli_and_library_agree_on_the_config_path(self, proj, tmp_path, home):
        dots = tmp_path / "dots"
        dots.mkdir()
        os.symlink(dots, proj / ".claude")
        first = _run("install", "-p", str(proj), "--with-config")
        second = _run("install", "-p", str(proj), "--with-config")
        path = str(dots / "deploy-config.json")
        assert path in first.output and path in second.output

    def test_uninstall_errors_name_the_path(self, proj):
        out = claude_skills.install("deploy-and-test", project=proj)
        out.path.parent.chmod(0o555)
        try:
            if os.access(out.path.parent, os.W_OK):
                pytest.skip("running as root")
            with pytest.raises(claude_skills.SkillError, match=str(out.path)):
                claude_skills.uninstall("deploy-and-test", project=proj)
        finally:
            out.path.parent.chmod(0o755)


class TestUninstall:
    def test_only_labctls_own_skills(self, proj):
        mine = proj / ".claude" / "skills" / "mine"
        mine.mkdir(parents=True)
        (mine / "SKILL.md").write_text("my own skill")
        with pytest.raises(claude_skills.SkillError, match="no bundled skill"):
            claude_skills.uninstall("mine", project=proj, force=True)
        assert (mine / "SKILL.md").read_text() == "my own skill"

    def test_remove_then_absent(self, proj):
        claude_skills.install("deploy-and-test", project=proj)
        out = claude_skills.uninstall("deploy-and-test", project=proj)
        assert out.status == "removed"
        assert not out.path.parent.exists()
        assert claude_skills.uninstall("deploy-and-test", project=proj).status == (
            "absent"
        )

    def test_edited_copy_needs_force(self, proj):
        out = claude_skills.install("deploy-and-test", project=proj)
        out.path.write_text(_edited())
        with pytest.raises(claude_skills.SkillError, match="--force"):
            claude_skills.uninstall("deploy-and-test", project=proj)
        assert claude_skills.uninstall(
            "deploy-and-test", project=proj, force=True
        ).status == ("removed")


class TestDeployConfig:
    def test_template_written_once(self, proj):
        path = claude_skills.write_deploy_config_template(proj)
        assert json.loads(path.read_text()) == claude_skills.DEPLOY_CONFIG_EXAMPLE
        path.write_text("{}")
        assert claude_skills.write_deploy_config_template(proj) is None
        assert path.read_text() == "{}"


class TestCli:
    def test_install_list_uninstall(self, proj, home):
        result = _run("install", "-p", str(proj))
        assert result.exit_code == 0, result.output
        assert "Installed" in result.output
        assert "deploy-config.json (not there yet)" in result.output
        assert "MCP server" in result.output
        listed = _run("list", "-p", str(proj)).output
        assert "deploy-and-test: project current; user not installed" in listed
        result = _run("uninstall", "-p", str(proj))
        assert result.exit_code == 0 and "Removed" in result.output

    def test_with_config(self, proj, home):
        result = _run("install", "-p", str(proj), "--with-config")
        assert result.exit_code == 0, result.output
        assert (proj / ".claude" / "deploy-config.json").exists()
        assert "Wrote an example" in result.output
        again = _run("install", "-p", str(proj), "--with-config")
        assert "Using" in again.output

    def test_differs_exits_1(self, proj, home):
        _run("install", "-p", str(proj))
        (proj / ".claude/skills/deploy-and-test/SKILL.md").write_text(_edited())
        result = _run("install", "-p", str(proj))
        assert result.exit_code == 1
        assert "--force" in result.output

    def test_project_and_user_together_refused(self, proj, home):
        result = _run("install", "-p", str(proj), "--user")
        assert result.exit_code == 2

    def test_user_with_config_refused(self, home):
        result = _run("install", "--user", "--with-config")
        assert result.exit_code == 2
        assert not (home / ".claude" / "skills").exists()


PRE_MARKER = b"---\nname: deploy-and-test\n---\nan old labctl version\n"


class TestProjectOwnSkill:
    """#106: a project's own skill under labctl's skill name is never
    replaced or removed, even with --force (SLM-OS's was, once)."""

    PROJECT_SKILL = "---\nname: deploy-and-test\n---\nSLM-OS's own procedure\n"

    def _own(self, proj) -> Path:
        d = proj / ".claude" / "skills" / "deploy-and-test"
        d.mkdir(parents=True)
        (d / "SKILL.md").write_text(self.PROJECT_SKILL)
        return d / "SKILL.md"

    def test_bundled_skill_carries_the_marker(self):
        """The marker's digest matches the skill's text. After editing
        SKILL.md, raise its rev and put the digest this test prints into
        its marker line."""
        raw = claude_skills.text("deploy-and-test")
        split = claude_skills._split_marker(raw)
        assert split is not None, "the marker must follow the frontmatter"
        assert split.name == "deploy-and-test"
        assert split.rev >= 2  # the versions before the marker are rev 1
        expected = claude_skills.body_digest(raw)
        assert split.digest == expected, f"set the marker's sha256 to {expected}"
        assert claude_skills.classify("deploy-and-test", raw) == "current"

    @staticmethod
    def _marked(rev_delta: int, extra: bytes = b"\nanother version's line\n") -> bytes:
        """An unedited marked version ``rev_delta`` revisions from the
        bundled one, with different text and a digest that matches it."""
        raw = claude_skills.text("deploy-and-test") + extra
        rev = claude_skills._split_marker(raw).rev + rev_delta
        raw = re.sub(rb"rev=[0-9]+", b"rev=%d" % rev, raw, count=1)
        digest = claude_skills.body_digest(raw)
        return re.sub(rb"sha256=[0-9a-f]{64}", b"sha256=" + digest.encode(), raw)

    def _older_marked(self) -> bytes:
        return self._marked(-1)

    def _write(self, proj, data: bytes) -> Path:
        d = proj / ".claude" / "skills" / "deploy-and-test"
        d.mkdir(parents=True)
        (d / "SKILL.md").write_bytes(data)
        return d / "SKILL.md"

    @pytest.mark.parametrize("rev_delta", [1, 0], ids=["later-rev", "same-rev"])
    def test_newer_version_needs_force(self, proj, rev_delta):
        """An older labctl doesn't silently downgrade a copy from a newer
        one (or one whose text differs at the same revision)."""
        newer = self._marked(rev_delta)
        path = self._write(proj, newer)
        assert claude_skills.status("deploy-and-test", project=proj) == (
            "newer version"
        )
        with pytest.raises(claude_skills.SkillError, match="newer version.*--force"):
            claude_skills.install("deploy-and-test", project=proj)
        assert path.read_bytes() == newer
        out = claude_skills.install("deploy-and-test", project=proj, force=True)
        assert out.status == "updated"
        assert path.read_bytes() == claude_skills.text("deploy-and-test")

    def test_current_with_other_line_endings_is_current(self, proj):
        crlf = claude_skills.text("deploy-and-test").replace(b"\n", b"\r\n")
        path = self._write(proj, crlf)
        assert claude_skills.status("deploy-and-test", project=proj) == "current"
        assert claude_skills.install("deploy-and-test", project=proj).status == (
            "unchanged"
        )
        assert path.read_bytes() == crlf

    def test_older_marked_version_updates_without_force(self, proj):
        d = proj / ".claude" / "skills" / "deploy-and-test"
        d.mkdir(parents=True)
        (d / "SKILL.md").write_bytes(self._older_marked().replace(b"\n", b"\r\n"))
        assert claude_skills.status("deploy-and-test", project=proj) == (
            "older version"
        )
        out = claude_skills.install("deploy-and-test", project=proj)
        assert out.status == "updated"

    def test_edited_older_marked_version_needs_force(self, proj):
        d = proj / ".claude" / "skills" / "deploy-and-test"
        d.mkdir(parents=True)
        (d / "SKILL.md").write_bytes(self._older_marked() + b"my note\n")
        assert claude_skills.status("deploy-and-test", project=proj) == "edited"
        with pytest.raises(claude_skills.SkillError, match="--force"):
            claude_skills.install("deploy-and-test", project=proj)

    @pytest.mark.parametrize("force", [False, True])
    def test_marker_quoted_elsewhere_doesnt_count(self, proj, force):
        """Only the line right after the frontmatter is the marker: a copy
        quoted in a project's own skill doesn't make it labctl's."""
        quoted = claude_skills.text("deploy-and-test").decode()
        own = (
            self.PROJECT_SKILL
            + "\nlabctl's skill looks like this:\n\n```\n"
            + quoted
            + "```\n"
        )
        path = self._own(proj)
        path.write_text(own)
        assert claude_skills.status("deploy-and-test", project=proj) == ("not labctl's")
        with pytest.raises(claude_skills.SkillError, match="not labctl's skill"):
            claude_skills.install("deploy-and-test", project=proj, force=force)
        assert path.read_text() == own

    def test_marker_of_another_skill_doesnt_count(self, proj):
        raw = claude_skills.text("deploy-and-test").replace(
            b"labctl-bundled-skill: deploy-and-test ",
            b"labctl-bundled-skill: other-skill ",
        )
        assert claude_skills.classify("deploy-and-test", raw) == "foreign"

    def test_bundled_skill_is_not_in_the_frozen_list(self):
        """The pre-marker list is frozen; a new version needs no entry."""
        import hashlib

        digest = hashlib.sha256(claude_skills.text("deploy-and-test")).hexdigest()
        assert digest not in claude_skills._PRE_MARKER_SHA256["deploy-and-test"]

    @pytest.mark.parametrize("force", [False, True])
    def test_install_refuses(self, proj, force):
        path = self._own(proj)
        with pytest.raises(claude_skills.SkillError, match="not labctl's skill"):
            claude_skills.install("deploy-and-test", project=proj, force=force)
        assert path.read_text() == self.PROJECT_SKILL

    @pytest.mark.parametrize("force", [False, True])
    def test_uninstall_refuses(self, proj, force):
        path = self._own(proj)
        with pytest.raises(claude_skills.SkillError, match="not labctl's skill"):
            claude_skills.uninstall("deploy-and-test", project=proj, force=force)
        assert path.read_text() == self.PROJECT_SKILL

    def test_marker_removed_makes_it_the_projects(self, proj):
        """Deleting the marker line is how a project adopts the skill."""
        out = claude_skills.install("deploy-and-test", project=proj)
        marker = claude_skills.MARKER.format(name="deploy-and-test")
        adopted = "".join(
            line
            for line in out.path.read_text().splitlines(keepends=True)
            if not line.startswith(marker)
        )
        out.path.write_text(adopted)
        with pytest.raises(claude_skills.SkillError, match="not labctl's skill"):
            claude_skills.install("deploy-and-test", project=proj, force=True)
        assert out.path.read_text() == adopted

    @pytest.mark.parametrize(
        "on_disk",
        [
            PRE_MARKER,
            PRE_MARKER.replace(b"\n", b"\r\n"),
            PRE_MARKER + b"\n\n",
            PRE_MARKER.rstrip(b"\n"),
        ],
        ids=["as-shipped", "crlf", "extra-newlines", "no-final-newline"],
    )
    def test_pre_marker_version_needs_force(self, proj, monkeypatch, on_disk):
        """A version from before the marker carries nothing that says labctl
        installed it (a project may have adopted one), so it is replaced or
        removed only with --force, as before #106."""
        import hashlib

        monkeypatch.setitem(
            claude_skills._PRE_MARKER_SHA256,
            "deploy-and-test",
            frozenset({hashlib.sha256(PRE_MARKER).hexdigest()}),
        )
        d = proj / ".claude" / "skills" / "deploy-and-test"
        d.mkdir(parents=True)
        (d / "SKILL.md").write_bytes(on_disk)
        assert claude_skills.status("deploy-and-test", project=proj) == (
            "older version (before the marker)"
        )
        for call in (claude_skills.install, claude_skills.uninstall):
            with pytest.raises(claude_skills.SkillError, match="--force"):
                call("deploy-and-test", project=proj)
            assert (d / "SKILL.md").read_bytes() == on_disk
        out = claude_skills.install("deploy-and-test", project=proj, force=True)
        assert out.status == "updated"
        assert out.path.read_bytes() == claude_skills.text("deploy-and-test")

    @pytest.mark.parametrize("action", ["install", "uninstall"])
    def test_file_changed_after_check_is_left_alone(self, proj, monkeypatch, action):
        """A project's own skill written between the check and the
        replace/unlink (a git checkout, say) is not overwritten."""
        older = TestProjectOwnSkill._marked(-1)
        d = proj / ".claude" / "skills" / "deploy-and-test"
        d.mkdir(parents=True)
        (d / "SKILL.md").write_bytes(older)
        real = claude_skills.classify

        def classify_then_swap(name, existing):
            kind = real(name, existing)
            (d / "SKILL.md").write_text(self.PROJECT_SKILL)
            return kind

        monkeypatch.setattr(claude_skills, "classify", classify_then_swap)
        with pytest.raises(claude_skills.SkillError, match="changed while"):
            getattr(claude_skills, action)("deploy-and-test", project=proj)
        assert (d / "SKILL.md").read_text() == self.PROJECT_SKILL

    def test_status_names_each_kind(self, proj):
        path = self._own(proj)
        assert claude_skills.status("deploy-and-test", project=proj) == ("not labctl's")
        path.write_text(_edited())
        assert claude_skills.status("deploy-and-test", project=proj) == "edited"

    def test_cli_refusal(self, proj, home):
        path = self._own(proj)
        for args in (["install", "--force"], ["uninstall", "--force"]):
            result = _run(*args, "-p", str(proj))
            assert result.exit_code == 1
            assert "not labctl's skill" in result.output
            assert "Traceback" not in result.output
        assert path.read_text() == self.PROJECT_SKILL
        assert "project not labctl's" in _run("list", "-p", str(proj)).output


def test_every_pre_marker_version_in_git_is_recognised():
    """Every version of the skill in the repository's history that lacks
    the marker, at its current path and at the pre-#56
    ``skills/deploy-and-test.md``, is in the frozen list."""
    import hashlib
    import shutil
    import subprocess

    if shutil.which("git") is None or not (ROOT / ".git").exists():
        pytest.skip("not a git checkout")
    # Any marker form, including the unreleased one without a digest.
    marker = b"<!-- labctl-bundled-skill:"
    known = claude_skills._PRE_MARKER_SHA256["deploy-and-test"]
    checked = 0
    for path in (
        "skills/deploy-and-test.md",
        "src/labctl/skills/deploy-and-test/SKILL.md",
    ):
        log = subprocess.run(
            ["git", "log", "--format=%H", "--", path],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        if log.returncode:
            pytest.skip("git history unavailable")
        for commit in log.stdout.split():
            shown = subprocess.run(
                ["git", "show", f"{commit}:{path}"], cwd=ROOT, capture_output=True
            )
            if shown.returncode or marker in shown.stdout:
                continue  # deleted in this commit, or already marked
            digest = hashlib.sha256(claude_skills._normalized(shown.stdout)).hexdigest()
            assert digest in known, f"{path} at {commit[:7]} not recognised"
            checked += 1
    if checked == 0:
        pytest.skip("shallow clone: no history")


def test_marked_versions_in_git_raise_the_rev_when_the_text_changes():
    """Each commit that changes the bundled skill's text raises its rev,
    so an older labctl never sees a newer copy as older."""
    import subprocess

    if not (ROOT / ".git").exists():
        pytest.skip("not a git checkout")
    path = "src/labctl/skills/deploy-and-test/SKILL.md"
    log = subprocess.run(
        ["git", "log", "--reverse", "--format=%H", "--", path],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    if log.returncode:
        pytest.skip("git history unavailable")
    last = None
    for commit in log.stdout.split():
        shown = subprocess.run(
            ["git", "show", f"{commit}:{path}"], cwd=ROOT, capture_output=True
        )
        split = None if shown.returncode else claude_skills._split_marker(shown.stdout)
        if split is None:
            continue  # before the marker (or its unreleased forms)
        if last is not None and split.digest != last.digest:
            assert split.rev > last.rev, f"{commit[:7]}: text changed, rev didn't"
        last = split
