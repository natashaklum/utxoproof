"""Run logging: timestamped log mirroring and hang diagnostics."""

from __future__ import annotations

import time
from pathlib import Path

from utxoproof.log_tee import tee_output
from utxoproof.stack_watchdog import stack_watchdog


def test_tee_output_mirrors_lines_and_flushes_partial(tmp_path: Path, capsys) -> None:
    log = tmp_path / "logs" / "run.log"
    with tee_output(log) as path:
        assert path == log
        print("first line")
        print("partial line", end="")

    out = capsys.readouterr().out
    assert "first line" in out
    assert "partial line" in out
    text = log.read_text(encoding="utf-8")
    lines = text.splitlines()
    assert len(lines) == 2
    # "<YYYY-MM-DD HH:MM:SS> <message>"
    assert len(lines[0]) > 20 and lines[0][4] == "-" and lines[0][19] == " "
    assert lines[0].endswith("first line")
    assert lines[1].endswith("partial line")


def test_tee_output_without_path_is_a_noop(capsys) -> None:
    with tee_output(None) as path:
        assert path is None
        print("visible")
    assert "visible" in capsys.readouterr().out


def test_stack_watchdog_prints_periodic_dump(capsys) -> None:
    with stack_watchdog(0.01):
        time.sleep(0.05)
    out = capsys.readouterr().out
    assert "stack dump" in out
    assert "thread" in out


def test_stack_watchdog_is_off_by_default(capsys) -> None:
    with stack_watchdog(None):
        time.sleep(0.01)
    assert capsys.readouterr().out == ""
