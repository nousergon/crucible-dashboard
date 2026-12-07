"""The checker finds host tools under a caller's minimal PATH.

WHY (alpha-engine-config-I14905, 2026-12-07 03:05Z). The Gen qualification and
activation preflights run `check_memory_budget.py --preflight` with
PATH=/usr/bin:/bin. `ss` lives in /usr/sbin on Amazon Linux, so `listener_ports`
raised "No such file or directory: 'ss'", the whole capture was discarded, and
admission refused with every downstream reason (no admission samples, every
service cap unknown). The caller's PATH is searched first, then the system
directories.
"""

import os
from pathlib import Path

import pytest

from infrastructure import systemd_memory as memory


def _tool(directory: Path, name: str, output: str) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text(f"#!/bin/sh\nprintf '%s\\n' '{output}'\n")
    path.chmod(0o755)


def test_a_tool_outside_the_callers_path_is_found_in_the_system_directories(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sbin, empty = tmp_path / "sbin", tmp_path / "empty"
    empty.mkdir()
    _tool(sbin, "ss", "LISTEN 0 128 127.0.0.1:8502 0.0.0.0:*")
    monkeypatch.setenv("PATH", str(empty))
    monkeypatch.setattr(memory, "_SYSTEM_PATH", str(sbin))
    assert memory.listener_ports() == {8502}


def test_the_callers_path_still_wins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    first, system = tmp_path / "first", tmp_path / "system"
    _tool(first, "ss", "LISTEN 0 128 127.0.0.1:1111 0.0.0.0:*")
    _tool(system, "ss", "LISTEN 0 128 127.0.0.1:2222 0.0.0.0:*")
    monkeypatch.setenv("PATH", str(first))
    monkeypatch.setattr(memory, "_SYSTEM_PATH", str(system))
    assert memory.listener_ports() == {1111}


def test_a_missing_tool_is_a_named_refusal_not_a_bare_errno(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(memory, "_SYSTEM_PATH", str(tmp_path))
    with pytest.raises(RuntimeError, match="ss is not installed"):
        memory.listener_ports()


def test_the_system_search_covers_sbin() -> None:
    assert {"/usr/sbin", "/sbin"} <= set(memory._SYSTEM_PATH.split(os.pathsep))
