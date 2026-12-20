"""
Which build of labctl this is (#138, D026).

``__version__`` stays the same from one deploy to the next, so it can't
tell a server running old code from one running the installed code. The
build identity comes from the install itself: pip writes the
distribution's ``RECORD`` (the SHA-256 of every installed file) anew on
every install, so its modification time and contents name one install.
Nothing has to be stamped, and ``pip install`` by hand counts too.

Only code installed next to its own ``.dist-info`` has a build. A source
tree (``PYTHONPATH=src``, an editable install) has none: its files change
under a running process all the time, and that is not a deploy.

Standard library only and quick to import: it is read first, before the
rest of labctl (see ``LOADED``).
"""

import hashlib
import os
import re
import stat
import threading
import time
from datetime import datetime, timezone
from typing import Callable, Optional

_DIST_INFO = re.compile(r"embedded_lab_control-[^/]*\.dist-info")
# RECORD is about 10 KB; far past that, the file isn't pip's.
_MAX_RECORD_BYTES = 4 << 20
BUILD_ID = re.compile(r"\d{8}T\d{6}\.\d{3}Z-[0-9a-f]{12}")

# Where this process's labctl package is. Not resolved: the .dist-info is
# looked for beside the package as it was imported.
PACKAGE_DIR = os.path.dirname(os.path.abspath(__file__))


def read_regular_file(path: str, limit: int) -> tuple[bytes, os.stat_result]:
    """The contents and stat of a regular file of at most ``limit`` bytes.

    ``labctl mcp ps`` reads files other users control, as root from
    update.sh: never follow a symlink, nor block on a FIFO or device.
    Raises OSError for anything else.
    """
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with open(fd, "rb") as f:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(f"not a regular file: {path}")
        data = f.read(limit + 1)
    if len(data) > limit:
        raise OSError(f"larger than {limit} bytes: {path}")
    return data, st


def installed_build(package_dir: str = PACKAGE_DIR) -> Optional[str]:
    """The build now installed at ``package_dir`` (a ``labctl`` package
    directory): ``<install time, UTC>-<12 hex digits of RECORD's hash>``.

    None when there is none to be found: a source tree, or an install
    under way (pip removes the old files before it writes the new ones).
    About 0.1 ms.
    """
    site = os.path.dirname(package_dir)
    newest = None
    try:
        names = [n for n in os.listdir(site) if _DIST_INFO.fullmatch(n)]
    except (OSError, ValueError):  # ValueError: a path no file can have
        return None
    for name in names:  # one, unless an install was cut short
        try:
            data, st = read_regular_file(
                os.path.join(site, name, "RECORD"), _MAX_RECORD_BYTES
            )
        except (OSError, ValueError):
            continue
        if newest is None or st.st_mtime_ns > newest[0]:
            newest = (st.st_mtime_ns, data)
    if newest is None:
        return None
    mtime_ns, data = newest
    try:
        when = datetime.fromtimestamp(mtime_ns // 10**9, timezone.utc)
    except (ValueError, OverflowError, OSError):  # e.g. the year 10000
        return None
    return (
        f"{when:%Y%m%dT%H%M%S}.{mtime_ns // 10**6 % 1000:03d}Z-"
        f"{hashlib.sha256(data).hexdigest()[:12]}"
    )


# The build of a process that started in the middle of an install, when its
# code was there but pip had not written RECORD yet. Not the ID of any
# install, so the process counts as outdated once the install is done: it
# may have loaded a mix of files.
MID_INSTALL = "00000000T000000.000Z-000000000000"


def build_to_load(package_dir: str = PACKAGE_DIR) -> Optional[str]:
    """The build of a process importing ``package_dir`` now; None only for
    a source tree. Code in a site-packages directory was installed, so
    when there is no build to read there, an install is under way."""
    build = installed_build(package_dir)
    if build is None and os.path.basename(os.path.dirname(package_dir)) in (
        "site-packages",
        "dist-packages",
    ):
        return MID_INSTALL
    return build


# The build this process runs. Read when labctl.cli or labctl.mcp_server
# starts importing labctl: an install that lands while the rest is being
# imported then counts as newer, never as the one that was loaded.
LOADED: Optional[str] = build_to_load()


class BuildWatch:
    """Whether the installed build is still the loaded one, looked up at
    most every ``interval`` seconds."""

    def __init__(
        self,
        loaded: Optional[str],
        package_dir: str = PACKAGE_DIR,
        *,
        interval: float = 5.0,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.loaded = loaded
        self.package_dir = package_dir
        self.interval = interval
        self._clock = clock
        self._lock = threading.Lock()
        self._checked: Optional[float] = None
        self._newer: Optional[str] = None

    def newer_build(self) -> Optional[str]:
        """The installed build, when it isn't the loaded one; else None.

        None too for a source tree (nothing to compare), and while no
        build is installed (an install under way): the answer comes a few
        seconds later, when pip is done.
        """
        if self.loaded is None:
            return None
        with self._lock:
            now = self._clock()
            if self._checked is None or now - self._checked >= self.interval:
                self._checked = now
                installed = installed_build(self.package_dir)
                self._newer = installed if installed != self.loaded else None
            return self._newer
