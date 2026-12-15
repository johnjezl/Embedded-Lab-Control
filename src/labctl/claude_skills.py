"""
Claude Code skills shipped with labctl, and installing them (#56).

The skills live in the package (``labctl/skills/<name>/SKILL.md``), so a
PyPI install has them. ``labctl skill install`` copies one to where Claude
Code loads it: ``<project>/.claude/skills/<name>/SKILL.md`` or
``~/.claude/skills/<name>/SKILL.md``.

The skills directory (``.claude/skills``) is resolved once, so a ``.claude``
kept in a dotfiles repository and symlinked in works. Below it nothing is
followed: ``<name>/`` is opened with ``O_NOFOLLOW`` (labctl.core.safe_open),
``SKILL.md`` is read without following or blocking (a symlink or FIFO
there is refused: remove it by hand), and the new file is written to a
temporary name and then linked (a first install, which so can't overwrite
a copy that appeared meanwhile) or renamed into place.

Only labctl's own copy is ever replaced or removed (#106): a project may
keep its own skill under the same name (SLM-OS's ``deploy-and-test`` was
once overwritten by ``--force``). labctl's copy is one that carries the
marker line right after its frontmatter (in every bundled skill since
#106; it holds the skill's revision and the sha256 of the rest of the
file, so an unedited copy of any marked version is recognised and placed
before or after this one), or one identical to a version shipped before
the marker (:data:`_PRE_MARKER_SHA256`), line endings aside. An unedited
older marked version is updated without ``--force``; a newer one (from a
newer labctl), an edited copy that keeps the marker, and a version from
before the marker (nothing in it says labctl installed it) need
``--force``; any other file is never touched, with or without it. The
file is checked again right before it is replaced or removed. After editing a bundled
SKILL.md, raise its marker's rev and update its digest
(tests/unit/test_claude_skills.py prints the value).
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import secrets
import stat
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import NamedTuple, Optional

from labctl.core.safe_open import open_dir_nofollow, open_regular_nonblocking

SKILL_FILE = "SKILL.md"

# The skill reads per-target settings from this file in the project.
DEPLOY_CONFIG = Path(".claude") / "deploy-config.json"
DEPLOY_CONFIG_EXAMPLE = {
    "targets": {
        "my-board": {
            "build_command": "make",
            "binary": "build/kernel.img",
            "sd_dest": "kernel.img",
            "partition": 1,
            "serial_port": "my-board",
            "success_pattern": "login:",
            "boot_timeout": 30,
        }
    },
    "default_target": "my-board",
}


class SkillError(Exception):
    """An install or uninstall that can't be done (the message says why)."""


@dataclass(frozen=True)
class Outcome:
    """What ``install``/``uninstall`` did: ``status`` is ``installed``,
    ``updated``, ``unchanged``, ``removed`` or ``absent``."""

    status: str
    path: Path


#: The line that marks a file as labctl's own copy of a skill. It must be
#: the first non-blank line after the frontmatter (anywhere else, a quoted
#: copy in a project's own skill, doesn't count). It carries the skill's
#: revision (raised with every change to the bundled text; the versions
#: before the marker count as revision 1), so an older labctl never
#: silently downgrades a newer copy, and the sha256 of the rest of the file
#: (:func:`body_digest`), so an unedited copy of any marked version is told
#: from an edited one without a list.
_MARKER_RE = re.compile(
    rb"<!-- labctl-bundled-skill: (?P<name>[A-Za-z0-9_-]+) rev=(?P<rev>[0-9]{1,9}) "
    rb"sha256=(?P<digest>[0-9a-f]{64})\.[^\n]*-->[ \t]*"
)
MARKER = "<!-- labctl-bundled-skill: {name} rev="


class _Marker(NamedTuple):
    name: str
    rev: int
    digest: str
    rest: bytes  # the file without its marker line


#: sha256 (of :func:`_normalized` bytes) of every version of the skill
#: labctl shipped before the marker existed: ``SKILL.md`` in the package
#: since #56, and ``skills/deploy-and-test.md`` in the repository before
#: it, which the README then said to copy by hand. Frozen: every later
#: version carries the marker.
_PRE_MARKER_SHA256 = {
    "deploy-and-test": frozenset(
        {
            # skills/deploy-and-test.md (before #56)
            "a6ae671f6602ddad26d07ad1db5d7cf3648dd26b72017bab2eaee2056859947f",
            "b680c71a1a8e9e348855f3019b645cf79806d6a8383bf78f2b752009ff408a84",
            "b76968d083ca5ee9f1e5d87f10c54445beab1cbc5dc2b5bf6bea4042ba5efd9b",
            "8679b3d9b8b45ef70439155500fc1008aa9ac707617b54c03c91c342c0d5182b",
            "5cfb7c64dd7cc5994b64ffa9eba3169b4c3c310d4a8ae8c13a95b65daea72b57",
            "757d53111bbde6ee5b3ccf73cb0dbfa193da33153cc749cac9c207a44c09b65b",
            # src/labctl/skills/deploy-and-test/SKILL.md
            "7f3a84cd488aff978f9ed69025367f0a242fe704f2012c6a7040deed9f6dc824",
            "d743ff9767ea7f6dd6cc11b6d638b712cb27531edf77460874e469d3c031fc0a",
            "2a74d9a43b368e32b563adcaf7fe7d0f759b5df21d403f5727ff1b922200c822",
            "2b2ec5f8558da440ae000caf502ce881099a55ed6cc4cd1e0d8e77b0e313be4e",
            "99fb3fcc27455264998bc33d7918071f75d55e42abde3ecafe1468726750839f",
            "1664fc557f2c33294a767b4244c1cc3a066ae46668b2a3b2a749727d937e2f2c",
            "6f72416043ed1160c4396844efab7bc22832fc7243c2efefae94e07d6b40f262",
            "1f5ac2959743587e9a57de83323326ae1f64c6d35fd8f8279d759d2f49fe3add",
        }
    ),
}


def _normalized(data: bytes) -> bytes:
    """``data`` with CRLF line ends and trailing whitespace evened out, so
    an editor's or a checkout's line-ending change doesn't hide an
    unedited copy."""
    return data.replace(b"\r\n", b"\n").rstrip() + b"\n"


def _split_marker(data: bytes) -> Optional[_Marker]:
    """The marker of ``data`` when it is the first non-blank line after
    the frontmatter; else None."""
    lines = data.replace(b"\r\n", b"\n").split(b"\n")
    if not lines or lines[0].strip() != b"---":
        return None
    try:
        end = next(i for i in range(1, len(lines)) if lines[i].strip() == b"---")
    except StopIteration:
        return None
    at = end + 1
    while at < len(lines) and not lines[at].strip():
        at += 1
    m = _MARKER_RE.fullmatch(lines[at]) if at < len(lines) else None
    if m is None:
        return None
    rest = b"\n".join(lines[:at] + lines[at + 1 :])
    return _Marker(m["name"].decode(), int(m["rev"]), m["digest"].decode(), rest)


def body_digest(data: bytes) -> Optional[str]:
    """The sha256 a marked file's marker should carry: of the file
    without its marker line, line ends evened out. None if unmarked."""
    split = _split_marker(data)
    if split is None:
        return None
    return hashlib.sha256(_normalized(split.rest)).hexdigest()


def classify(name: str, existing: bytes) -> str:
    """Whose ``SKILL.md`` ``existing`` is, line ends aside:

    - ``current``: the bundled one;
    - ``older``: an unedited copy of an earlier marked revision;
    - ``legacy``: an unedited copy of a version from before the marker.
      It has nothing that says labctl installed it (a project may have
      adopted one as its own), so it is replaced or removed only with
      ``--force``, as before #106;
    - ``newer``: an unedited copy of a later revision (from a newer
      labctl), or of the same revision with other text;
    - ``edited``: labctl's marked copy, changed by hand;
    - ``foreign``: not labctl's: a project's own skill under the same
      name (#106), or labctl's pre-marker copy edited by hand, which
      can't be told apart from one.
    """
    bundled_text = text(name)
    if existing == bundled_text:
        return "current"
    split = _split_marker(existing)
    if split is not None and split.name == name:
        if body_digest(existing) != split.digest:
            return "edited"
        ours = _split_marker(bundled_text)
        if ours is None or split.rev > ours.rev:
            return "newer"
        if split.rev < ours.rev:
            return "older"
        return "current" if split.digest == ours.digest else "newer"
    digest = hashlib.sha256(_normalized(existing)).hexdigest()
    if digest in _PRE_MARKER_SHA256.get(name, frozenset()):
        return "legacy"
    return "foreign"


def _foreign(path: Path, doing: str) -> SkillError:
    return SkillError(
        f"{path} is not labctl's skill (no labctl marker line): it looks like "
        f"this project's own skill of the same name, so labctl won't {doing} "
        "it, even with --force. If it is labctl's skill from 0.3.0 or "
        "earlier that you edited by hand (no marker then), or you want labctl's "
        "instead of the project's, move it aside or delete it yourself, "
        "then run install again"
    )


def bundled() -> list[str]:
    """Names of the skills shipped with labctl."""
    root = resources.files("labctl").joinpath("skills")
    return sorted(
        entry.name
        for entry in root.iterdir()
        if entry.is_dir() and entry.joinpath(SKILL_FILE).is_file()
    )


def text(name: str) -> bytes:
    """The bundled ``SKILL.md`` of ``name`` (SkillError if unknown)."""
    if name not in bundled():
        known = ", ".join(bundled()) or "none"
        raise SkillError(f"no bundled skill {name!r} (bundled: {known})")
    return resources.files("labctl").joinpath("skills", name, SKILL_FILE).read_bytes()


def _base(project: Optional[Path], user: bool) -> Path:
    if user:
        return Path.home()
    base = project or Path.cwd()
    if not base.is_dir():
        what = "is not a directory" if base.exists() else "does not exist"
        raise SkillError(f"project directory {base} {what}")
    return base


def skills_dir(*, project: Optional[Path] = None, user: bool = False) -> Path:
    """Where Claude Code loads skills: the user's or a project's, resolved
    (symlinks up to ``.claude/skills`` are the user's layout, e.g. a
    dotfiles repository)."""
    return Path(os.path.realpath(_base(project, user) / ".claude" / "skills"))


def target(name: str, *, project: Optional[Path] = None, user: bool = False) -> Path:
    return skills_dir(project=project, user=user) / name / SKILL_FILE


def _read_existing(dir_fd: int, where: Path) -> Optional[bytes]:
    """The current ``SKILL.md`` in ``dir_fd`` (``where``, for messages),
    or None. A symlink, FIFO or other non-regular file there is refused
    (never read through, never blocking on)."""
    try:
        fd = open_regular_nonblocking(SKILL_FILE, os.O_RDONLY, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    except OSError as e:
        if e.errno in (errno.ELOOP, errno.EINVAL):
            raise SkillError(
                f"{where} is not a regular file (a symlink?); not touching it: "
                "remove it by hand"
            ) from e
        raise
    with os.fdopen(fd, "rb") as f:
        return f.read()


def _open_dir(path: Path, *, create: bool) -> int:
    """``path``'s directory (created with ``create``), the last component
    opened without following a symlink."""
    try:
        return open_dir_nofollow(str(path), create=create)
    except OSError as e:
        if e.errno in (errno.ELOOP, errno.ENOTDIR):
            raise SkillError(f"{path}: a symlink or file is in the way") from e
        if isinstance(e, FileNotFoundError):
            raise
        raise SkillError(f"{path}: {e.strerror}") from e


def _check_unchanged(dir_fd: int, checked: bytes, where: Path) -> None:
    """Refuse if ``SKILL.md`` is no longer the ``checked`` bytes: another
    tool (a ``git checkout``, an editor) changed it after it was
    classified, so it may now be a project's own skill. Done right before
    the rename or unlink; it narrows the window, it can't close it."""
    if _read_existing(dir_fd, where) != checked:
        raise SkillError(f"{where} changed while installing; run the command again")


def _write_new(
    dir_fd: int,
    content: bytes,
    where: Path,
    *,
    replace: Optional[bytes],
) -> None:
    """Write ``content`` to ``SKILL.md`` in ``dir_fd`` via a temporary
    file. With ``replace`` (the bytes the existing file was classified
    as), renamed over it once it is checked to still hold them; else
    linked, which fails if a ``SKILL.md`` appeared since it was checked (no
    silent overwrite)."""
    tmp = f".{SKILL_FILE}.{secrets.token_hex(8)}.tmp"
    fd = os.open(
        tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644, dir_fd=dir_fd
    )
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(content)
        if replace is not None:
            _check_unchanged(dir_fd, replace, where)
            os.replace(tmp, SKILL_FILE, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            return
        try:
            os.link(tmp, SKILL_FILE, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        except FileExistsError as e:
            raise SkillError(
                f"{where} appeared while installing; run install again"
            ) from e
        except OSError as e:
            if e.errno not in (errno.EPERM, errno.EOPNOTSUPP, errno.ENOSYS):
                raise
            # No hard links here (sshfs, vfat, ...): rename, after making
            # sure nothing appeared meanwhile.
            if _read_existing(dir_fd, where) is not None:
                raise SkillError(
                    f"{where} appeared while installing; run install again"
                ) from e
            os.replace(tmp, SKILL_FILE, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    finally:
        try:
            os.unlink(tmp, dir_fd=dir_fd)
        except FileNotFoundError:
            pass  # renamed into place


def install(
    name: str,
    *,
    project: Optional[Path] = None,
    user: bool = False,
    force: bool = False,
) -> Outcome:
    """Install the bundled skill ``name``. An existing ``SKILL.md`` is
    replaced when it is an unedited version labctl shipped, or, with
    ``force``, an edited copy of labctl's. A file that isn't labctl's
    (#106) never is."""
    content = text(name)
    path = target(name, project=project, user=user)
    dir_fd = _open_dir(path.parent, create=True)
    try:
        try:
            existing = _read_existing(dir_fd, path)
            kind = None if existing is None else classify(name, existing)
            if kind == "current":
                return Outcome("unchanged", path)
            if kind == "foreign":
                raise _foreign(path, "replace")
            if kind == "edited" and not force:
                raise SkillError(
                    f"{path} is labctl's skill, edited by hand; pass --force "
                    "to replace it with the bundled version"
                )
            if kind == "newer" and not force:
                raise SkillError(
                    f"{path} is a newer version of labctl's skill (installed by "
                    "a newer labctl); pass --force to replace it with this "
                    "labctl's version"
                )
            if kind == "legacy" and not force:
                raise SkillError(
                    f"{path} is labctl's skill from before the marker line "
                    "(or a project's copy of it); pass --force to replace it "
                    "with the bundled version"
                )
            _write_new(dir_fd, content, path, replace=existing)
        except OSError as e:
            raise SkillError(f"{path}: {e.strerror or e}") from e
    finally:
        os.close(dir_fd)
    return Outcome("installed" if existing is None else "updated", path)


def uninstall(
    name: str,
    *,
    project: Optional[Path] = None,
    user: bool = False,
    force: bool = False,
) -> Outcome:
    """Remove an installed bundled skill (and its directory, if then
    empty). Only labctl's own skills: another skill of the same layout,
    or a file under a bundled skill's name that isn't labctl's (#106), is
    never touched. An edited copy of labctl's is removed only with
    ``force``."""
    text(name)  # SkillError for a skill labctl doesn't ship
    path = target(name, project=project, user=user)
    try:
        skills_fd = _open_dir(path.parent.parent, create=False)
    except FileNotFoundError:
        return Outcome("absent", path)
    try:
        try:
            dir_fd = os.open(
                name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=skills_fd
            )
        except FileNotFoundError:
            return Outcome("absent", path)
        except OSError as e:
            if e.errno in (errno.ELOOP, errno.ENOTDIR):
                raise SkillError(
                    f"{path.parent}: a symlink or file is in the way"
                ) from e
            raise SkillError(f"{path.parent}: {e.strerror}") from e
        try:
            existing = _read_existing(dir_fd, path)
            if existing is None:
                return Outcome("absent", path)
            kind = classify(name, existing)
            if kind == "foreign":
                raise _foreign(path, "remove")
            if kind in ("edited", "legacy") and not force:
                why = (
                    "edited by hand"
                    if kind == "edited"
                    else "from before the marker line (or a project's copy of it)"
                )
                raise SkillError(
                    f"{path} is labctl's skill, {why}; pass --force to remove it"
                )
            _check_unchanged(dir_fd, existing, path)
            os.unlink(SKILL_FILE, dir_fd=dir_fd)
        except OSError as e:
            raise SkillError(f"{path}: {e.strerror or e}") from e
        finally:
            os.close(dir_fd)
        try:
            os.rmdir(name, dir_fd=skills_fd)
        except OSError:
            pass  # other files in it: leave them
    finally:
        os.close(skills_fd)
    return Outcome("removed", path)


def status(name: str, *, project: Optional[Path] = None, user: bool = False) -> str:
    """``current``, ``older version``, ``newer version``, ``edited``,
    ``not labctl's``, ``not installed`` or ``unreadable`` (with why) for an
    install of ``name``; read-only."""
    try:
        path = target(name, project=project, user=user)
        dir_fd = _open_dir(path.parent, create=False)
    except FileNotFoundError:
        return "not installed"
    except SkillError as e:
        return f"unreadable ({e})"
    try:
        existing = _read_existing(dir_fd, path)
    except (SkillError, OSError) as e:
        return f"unreadable ({getattr(e, 'strerror', None) or e})"
    finally:
        os.close(dir_fd)
    if existing is None:
        return "not installed"
    return {
        "current": "current",
        "older": "older version",
        "legacy": "older version (before the marker)",
        "newer": "newer version",
        "edited": "edited",
        "foreign": "not labctl's",
    }[classify(name, existing)]


def deploy_config_path(project: Path) -> Path:
    """Where the project's ``.claude/deploy-config.json`` is (resolved, as
    the skills directory is)."""
    return Path(os.path.realpath(_base(project, False) / ".claude")) / (
        DEPLOY_CONFIG.name
    )


def write_deploy_config_template(project: Path) -> Optional[Path]:
    """Write an example ``.claude/deploy-config.json`` if there is none;
    returns its path, or None when a regular file is there already
    (anything else there is refused)."""
    path = deploy_config_path(project)
    dir_fd = _open_dir(path.parent, create=True)
    try:
        try:
            fd = os.open(
                path.name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o644,
                dir_fd=dir_fd,
            )
        except FileExistsError:
            st = os.stat(path.name, dir_fd=dir_fd, follow_symlinks=False)
            if not stat.S_ISREG(st.st_mode):
                raise SkillError(
                    f"{path} is not a regular file (a symlink?); remove it or "
                    "point it at your config"
                ) from None
            return None
        except OSError as e:
            raise SkillError(f"{path}: {e.strerror}") from e
        with os.fdopen(fd, "w") as f:
            json.dump(DEPLOY_CONFIG_EXAMPLE, f, indent=2)
            f.write("\n")
    finally:
        os.close(dir_fd)
    return path
