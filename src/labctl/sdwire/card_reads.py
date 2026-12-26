"""The long SD card reads of one server process (#91, D035).

``sdwire_hash`` and ``sdwire_cat`` let go of the MCP server's hardware lock
while they read. A :class:`CardRead` keeps the board to the read meanwhile,
as a running boot test keeps its boards (D030): other calls look it up here.
"""

import threading
from typing import Any, Iterable


class CardRead:
    """One read by the tool ``tool``. ``hardware`` is the SDWire and plug
    outlet it uses, as ``ResourceManager.sbcs_sharing`` takes them: the
    board can be given others meanwhile. ``boards`` are the IDs of the
    boards on them when it begins (names can change too). ``owner`` is the
    ``ClaimActor`` that called it."""

    def __init__(
        self,
        *,
        tool: str,
        sbc_name: str,
        sbc_id: int,
        boards: Iterable[int],
        hardware: dict[str, Any],
        owner: Any,
    ):
        self.tool = tool
        self.sbc_name = sbc_name
        self.sbc_id = sbc_id
        self.boards = frozenset(boards) | {sbc_id}
        self.hardware = hardware
        self.owner = owner
        #: Set once the card is back, or stays on the host for good.
        self.over = threading.Event()


class CardReads:
    """The reads in progress. Calls add theirs under the hardware lock,
    after they checked that the board is free."""

    def __init__(self) -> None:
        self._running: list[CardRead] = []

    def add(self, read: CardRead) -> None:
        self._running.append(read)

    def end(self, read: CardRead) -> None:
        self._running.remove(read)
        read.over.set()

    def running(self) -> list[CardRead]:
        """Takes no lock (a signal handler asks)."""
        return list(self._running)

    def wait_over(self) -> None:
        for read in self.running():
            read.over.wait()
