#!/usr/bin/env python3
"""
Fail when test coverage is under the floors below (#48).

CI runs this after pytest, on every Python version it tests:

    pytest tests/ -n auto --cov=labctl --cov-report=xml:coverage.xml
    python scripts/check-coverage.py            # or: ... PATH/coverage.xml

Prints the measured number and the floor for the total and for each file,
and exits 1 if any is under its floor, or 2 if the report can't be used.

Percentages are compared unrounded, from the report's line counts: 74.6%
fails a floor of 75%, although coverage's own table shows it as 75%.
Standard library only.
"""

import sys
import xml.etree.ElementTree as ET

# The coverage floors, in percent; the only place they are set. Raise them as
# coverage rises, and don't lower them to get a change through: add tests.
TOTAL_FLOOR = 85
FILE_FLOORS = {
    "src/labctl/cli.py": 75,
}


class ReportError(Exception):
    """The coverage report is missing, unreadable or lacks what is checked."""


def read_counts(path: str) -> dict[str, tuple[int, int]]:
    """
    Read (covered, total) line counts from a coverage.py XML report.

    Args:
        path: The coverage.xml file

    Returns:
        The counts by name: "total", and each file in FILE_FLOORS

    Raises:
        ReportError: No usable report, or a checked file isn't in it
    """
    try:
        root = ET.parse(path).getroot()
        counts = {
            "total": (
                int(root.attrib["lines-covered"]),
                int(root.attrib["lines-valid"]),
            )
        }
        for cls in root.iter("class"):
            name = cls.attrib["filename"]
            if name in FILE_FLOORS:
                hits = [int(line.attrib["hits"]) for line in cls.findall("lines/line")]
                counts[name] = (sum(h > 0 for h in hits), len(hits))
    except (OSError, ET.ParseError, KeyError, ValueError) as e:
        raise ReportError(f"can't read {path}: {type(e).__name__}: {e}") from e

    for name in ("total", *FILE_FLOORS):
        # A renamed file or an empty report must not pass unnoticed.
        if counts.get(name, (0, 0))[1] == 0:
            raise ReportError(f"{path} has no measured lines for {name}")
    return counts


def check(name: str, covered: int, total: int, floor: int) -> bool:
    """Print one measurement against its floor; return whether it passes."""
    ok = covered * 100 >= floor * total
    # Cut to two decimals, not rounded, so a failure never reads "75.00%".
    hundredths = covered * 10000 // total
    print(
        f"{'ok  ' if ok else 'FAIL'} {name}: "
        f"{hundredths // 100}.{hundredths % 100:02d}% covered "
        f"({covered} of {total} lines), floor {floor}%"
    )
    return ok


def main(argv: list[str]) -> int:
    """Check the report named in argv (default coverage.xml)."""
    path = argv[0] if argv else "coverage.xml"
    try:
        counts = read_counts(path)
    except ReportError as e:
        print(f"check-coverage: {e}", file=sys.stderr)
        return 2

    floors = {"total": TOTAL_FLOOR, **FILE_FLOORS}
    results = [check(name, *counts[name], floor) for name, floor in floors.items()]
    if not all(results):
        print("Coverage is under a floor set in scripts/check-coverage.py: add tests.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
