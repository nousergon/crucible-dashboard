import os
import re
import select
import signal
import subprocess
import sys
from pathlib import Path

from tests.box_health_helpers import BOX_HEALTH, function_source


def test_sigterm_mid_section_preserves_one_run_record_and_finished_timings(
    tmp_path: Path,
) -> None:
    # Run the shipped snapshot and main path through the first sample, with
    # platform probes replaced by fixtures so the port probe can block on cue.
    setup_at = BOX_HEALTH.index("RUN_OUTCOME=error")
    sample_end = BOX_HEALTH.index("section_end sample_1", setup_at)
    main = BOX_HEALTH[setup_at:sample_end] + "section_end sample_1\n"
    fixture = """
set -uo pipefail
exec 3>&1
SERVICES=()
RELEASE_CAPPED=()
ENABLED_TIMER_UNITS=''
INSTALL_START_DEP_MEASURED=0
MANIFEST=fixture-manifest
RUN_GAUGES=''
SECTION_TIMINGS=''
MEM_MIN_MB=0
DISK_CRIT_PCT=99
DISK_WARN_PCT=90
BUDGET_CHECK="$TMPDIR/missing-budget"
SS_BIN=fixture_ss
emit_metrics() { :; }
install_start_dependency_scan() { :; }
timer_enablement_scan() { :; }
unmonitored_enabled_services() { :; }
root_disk_pct() { echo 1; }
workload_pause_unit_problems() { :; }
unit_props_load() { declare -gA UNIT_PROP=(); }
systemctl() { :; }
throttle_baseline_write() { :; }
fixture_ss() {
    exec "$FIXTURE_PYTHON" -c 'import os, signal; os.write(3, b"port probe started\\n"); signal.pause()'
}
"""
    functions = (
        "_section_now_us", "section_start", "section_end", "snapshot_problems", "log_run",
    )
    script = "\n".join([fixture, *(function_source(name) for name in functions), main])
    with subprocess.Popen(
        ["bash", "-c", script],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env={
            **os.environ,
            "TMPDIR": str(tmp_path),
            "INVOCATION_ID": "test-run",
            "FIXTURE_PYTHON": sys.executable,
        },
        start_new_session=True,
    ) as proc:
        assert proc.stdout is not None
        try:
            ready, _, _ = select.select([proc.stdout], [], [], 10)
            assert ready, "timed out waiting for the port probe"
            assert proc.stdout.readline() == "port probe started\n", proc.communicate(timeout=1)[1]
            # systemd sends TERM to the shell and the processes in its unit.
            os.killpg(proc.pid, signal.SIGTERM)
            _, stderr = proc.communicate(timeout=10)
        finally:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)

    assert proc.returncode == 143, stderr
    records = [line for line in stderr.splitlines() if line.startswith("box_health: run_id=")]
    assert len(records) == 1, stderr
    assert " outcome=killed exit=143 " in records[0]
    timings = records[0].split(" timings_ms=", 1)[1].split(" sample_detail=", 1)[0]
    assert re.findall(r"([a-z_0-9]+)=[0-9]+", timings) == [
        "emit_metrics", "install_start_dependency_scan", "timer_enablement_scan",
        "unmonitored_services_scan", "headroom_publish", "services",
        "budget_installed", "timers", "failed_units", "memory_pressure_and_state",
    ], timings
