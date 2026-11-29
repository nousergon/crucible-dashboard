"""Exercise the shipped ExecStopPost with cgroup files standing in for the kernel."""

import os
import shlex
import subprocess
from pathlib import Path

import pytest

DROPIN = (Path(__file__).resolve().parents[1] / "infrastructure" / "systemd"
          / "morning-signal.service.d" / "30-record-peak.conf")


def _record_peak(tmp_path: Path, group: str, peak: str | None) -> tuple[subprocess.CompletedProcess[str], Path]:
    cgroups = tmp_path / "cgroup"
    membership = tmp_path / "self-cgroup"
    membership.write_text(f"0::{group}\n")
    if peak is not None:
        counter = cgroups / group.removeprefix("/") / "memory.peak"
        counter.parent.mkdir(parents=True)
        counter.write_text(peak + "\n")
    log = tmp_path / "peak.log"
    line = next(line for line in DROPIN.read_text().splitlines() if line.startswith("ExecStopPost="))
    argv = shlex.split(line.partition("=")[2])
    argv[0] = argv[0].removeprefix("-")
    argv[-1] = (argv[-1].replace("%%", "%").replace("$$", "$")
                .replace("%N", "morning-signal")
                .replace("/sys/fs/cgroup", str(cgroups))
                .replace("/proc/self/cgroup", str(membership))
                .replace("/home/ec2-user/.morning-signal-peak.log", str(log)))
    return subprocess.run(argv, capture_output=True, text=True,
                          env={**os.environ, "SERVICE_RESULT": "success"}), log


@pytest.mark.parametrize("slice_name", ["system.slice", "batch-test.slice"])
def test_peak_follows_actual_cgroup(tmp_path: Path, slice_name: str) -> None:
    result, log = _record_peak(tmp_path, f"/{slice_name}/morning-signal.service", "234881024")
    assert result.returncode == 0, result.stderr
    assert log.read_text().split()[1:] == ["peak_bytes=234881024", "result=success"]


def test_missing_counter_is_visible_without_fabricating_a_peak(tmp_path: Path) -> None:
    result, log = _record_peak(tmp_path, "/batch-test.slice/morning-signal.service", None)
    assert result.returncode != 0
    assert "memory.peak" in result.stderr
    assert not log.exists()
