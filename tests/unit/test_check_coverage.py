"""Tests for scripts/check-coverage.py, CI's coverage gate (#48)."""

import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "check-coverage.py"
CLI = "src/labctl/cli.py"


def _report(path, total, cli, name=CLI):
    """Write a coverage.xml; total and cli are (covered, lines)."""
    lines = "".join(
        f'<line number="{n}" hits="{int(n <= cli[0])}"/>' for n in range(1, cli[1] + 1)
    )
    path.write_text(
        f'<?xml version="1.0" ?><coverage lines-covered="{total[0]}" '
        f'lines-valid="{total[1]}" line-rate="0"><packages><package><classes>'
        '<class filename="src/labctl/other.py"><lines>'
        '<line number="1" hits="0"/></lines></class>'
        f'<class filename="{name}"><lines>{lines}</lines></class>'
        "</classes></package></packages></coverage>"
    )
    return path


def _run(*args, cwd=None):
    return subprocess.run(
        [sys.executable, str(SCRIPT), *map(str, args)],
        capture_output=True,
        text=True,
        cwd=cwd,
    )


def test_at_the_floors_passes(tmp_path):
    result = _run(_report(tmp_path / "c.xml", (850, 1000), (75, 100)))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "total: 85.00% covered (850 of 1000 lines), floor 85%" in result.stdout
    assert f"{CLI}: 75.00% covered (75 of 100 lines), floor 75%" in result.stdout


def test_total_under_its_floor_fails(tmp_path):
    result = _run(_report(tmp_path / "c.xml", (849, 1000), (100, 100)))
    assert result.returncode == 1
    assert "FAIL total: 84.90% covered (849 of 1000 lines), floor 85%" in result.stdout
    assert f"ok   {CLI}" in result.stdout


def test_cli_under_its_floor_fails(tmp_path):
    result = _run(_report(tmp_path / "c.xml", (900, 1000), (746, 1000)))
    assert result.returncode == 1
    assert "ok   total" in result.stdout
    assert f"FAIL {CLI}: 74.60% covered (746 of 1000 lines), floor 75%" in result.stdout


def test_just_under_is_not_rounded_up(tmp_path):
    result = _run(_report(tmp_path / "c.xml", (84999, 100000), (7499, 10000)))
    assert result.returncode == 1
    assert "FAIL total: 84.99%" in result.stdout
    assert f"FAIL {CLI}: 74.99%" in result.stdout


def test_default_path_is_coverage_xml_in_the_current_directory(tmp_path):
    _report(tmp_path / "coverage.xml", (90, 100), (80, 100))
    assert _run(cwd=tmp_path).returncode == 0


@pytest.mark.parametrize("content", [None, "", "<coverage/>"])
def test_unusable_report_is_an_error(tmp_path, content):
    path = tmp_path / "c.xml"
    if content is not None:
        path.write_text(content)
    result = _run(path)
    assert result.returncode == 2
    assert "can't read" in result.stderr


def test_checked_file_missing_from_the_report_is_an_error(tmp_path):
    path = _report(tmp_path / "c.xml", (90, 100), (80, 100), name="src/labctl/x.py")
    result = _run(path)
    assert result.returncode == 2
    assert f"no measured lines for {CLI}" in result.stderr


def test_empty_report_is_an_error(tmp_path):
    result = _run(_report(tmp_path / "c.xml", (0, 0), (80, 100)))
    assert result.returncode == 2
    assert "no measured lines for total" in result.stderr
