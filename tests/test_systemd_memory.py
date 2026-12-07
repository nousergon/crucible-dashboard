"""A unit that exits between listing and reading is not a coverage gap.

WHY (crucible-dashboard#1032, measured 2026-11-30). A short-lived unit such as
`emit-oom-metric.service` is listed with a ControlGroup, then exits before its
memory is read. The read fails with FileNotFoundError, and 41 of 200 samples
that day were recorded as incomplete and paged. A unit whose cgroup is gone and
which systemd now reports as stopped uses no memory, so it is recorded like a
unit that had no cgroup at listing time. Every other failure keeps its finding.
"""

from pathlib import Path

import pytest

from infrastructure import systemd_memory as memory


MIB = 1024**2
JOB = "job.service"
JOB_GROUP = "/system.slice/job.service"
APP_GROUP = "/system.slice/app.service"
SPEC: memory.ObservationSpec = {
    "services": [{"unit": "app.service", "memory_high": "80M", "memory_max": "100M"}],
    "infrastructure_services": [{"unit": JOB, "reason": "short-lived host metric publisher"}],
}


def service(unit: str, group: str, *, kind: str = "simple") -> memory.Service:
    return memory.Service(unit, frozenset({unit}), "loaded", "active", kind, group, "static", "", 0)


def cgroup(root: Path, group: str, *, processes: str = "142", swap: bool = True) -> Path:
    directory = root / group.lstrip("/")
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "cgroup.procs").write_text(processes)
    (directory / "cgroup.events").write_text("populated 1\n")
    (directory / "memory.stat").write_text(f"anon {32 * MIB}\nfile 0\n")
    if swap:
        (directory / "memory.swap.current").write_text(str(8 * MIB))
    return directory


@pytest.fixture
def root(tmp_path: Path) -> Path:
    tree = tmp_path / "cgroup"
    cgroup(tree, "/", processes="")
    cgroup(tree, "/system.slice", processes="")
    cgroup(tree, APP_GROUP)
    return tree


def units(job: memory.Service) -> dict[str, memory.Service]:
    return {"app.service": service("app.service", APP_GROUP), JOB: job}


def test_oneshot_that_exits_between_listing_and_reading_is_between_runs(root, monkeypatch):
    # systemd lists the job as running with a cgroup; by the time the cgroup
    # tree is read, the job has exited and systemd removed its cgroup.
    state = {"listed": False}

    def systemctl(*args: str) -> str:
        if args[1] == "list-units":
            return f"app.service loaded active running App\n{JOB} loaded active running Job\n"
        assert args[1] == "show"
        blocks: list[str] = []
        for unit in args[args.index("--") + 1:]:
            if unit == JOB and state["listed"]:
                blocks.append(f"Id={JOB}\nActiveState=inactive\nSubState=dead")
                continue
            group = JOB_GROUP if unit == JOB else APP_GROUP
            kind = "oneshot" if unit == JOB else "simple"
            blocks.append(f"Id={unit}\nNames={unit}\nLoadState=loaded\nActiveState=active\n"
                          f"SubState=running\nType={kind}\nControlGroup={group}\nMainPID=7")
        state["listed"] = True
        return "\n\n".join(blocks) + "\n"

    monkeypatch.setattr(memory, "_command", systemctl)
    snapshot = memory.capture(SPEC, {}, root)
    assert snapshot.findings == []
    assert snapshot.application_bytes == 40 * MIB
    row = snapshot.rows[JOB]
    assert (row.state, row.control_group, row.working_set_bytes) == ("between-runs", None, None)
    assert JOB_GROUP not in snapshot.rows  # dropped from the inventory, no unowned row


def test_application_still_active_after_its_cgroup_vanished_keeps_the_finding(root):
    calls: list[str] = []

    def still_running(unit: str) -> tuple[str, str]:
        calls.append(unit)
        return "active", "running"

    group = "/system.slice/worker.service"
    spec: memory.ObservationSpec = {"services": [
        {"unit": "app.service", "memory_high": "80M", "memory_max": "100M"},
        {"unit": "worker.service", "memory_high": "80M", "memory_max": "100M"},
    ]}
    services = {"app.service": service("app.service", APP_GROUP),
                "worker.service": service("worker.service", group)}
    snapshot = memory.reconcile(spec, services, {}, root, unit_state=still_running)
    assert calls == ["worker.service"]
    assert snapshot.application_bytes is None
    assert any(f.startswith("worker.service: working set unreadable") for f in snapshot.findings)


def test_file_not_found_with_the_cgroup_still_present_keeps_the_finding(root):
    cgroup(root, JOB_GROUP, swap=False)
    calls: list[str] = []

    def stopped(unit: str) -> tuple[str, str]:
        calls.append(unit)
        return "inactive", "dead"

    snapshot = memory.reconcile(SPEC, units(service(JOB, JOB_GROUP, kind="oneshot")), {}, root,
                                unit_state=stopped)
    assert calls == []
    assert snapshot.application_bytes is None
    assert any(f.startswith(f"{JOB}: working set unreadable") and "memory.swap.current" in f
               for f in snapshot.findings)


def test_permission_error_keeps_the_finding_even_for_a_stopped_oneshot(root, monkeypatch):
    real_read = memory.read_working_set

    def denied(path: Path) -> int:
        if path == root / JOB_GROUP.lstrip("/"):
            raise PermissionError(13, "Permission denied", str(path))
        return real_read(path)

    monkeypatch.setattr(memory, "read_working_set", denied)
    snapshot = memory.reconcile(SPEC, units(service(JOB, JOB_GROUP, kind="oneshot")), {}, root,
                                unit_state=lambda _unit: ("inactive", "dead"))
    assert snapshot.application_bytes is None
    assert any(f.startswith(f"{JOB}: working set unreadable") and "Permission denied" in f
               for f in snapshot.findings)


@pytest.mark.parametrize("state", [("deactivating", "stop-sigterm"), ("deactivating", "final-sigterm"),
                                   ("failed", "failed")])
def test_oneshot_torn_down_or_restarting_after_listing_is_between_runs(root, state):
    # 2026-12-02 03:05Z: the cgroup was gone but systemd still said deactivating,
    # which paged emit-service-memory as an incomplete sample.
    snapshot = memory.reconcile(SPEC, units(service(JOB, JOB_GROUP, kind="oneshot")), {}, root,
                                unit_state=lambda _unit: state)
    assert snapshot.findings == []
    assert snapshot.rows[JOB].state == "between-runs"


def test_deactivating_application_without_a_cgroup_still_needs_its_pause_verified(root):
    group = "/system.slice/worker.service"
    spec: memory.ObservationSpec = {"services": [
        {"unit": "app.service", "memory_high": "80M", "memory_max": "100M"},
        {"unit": "worker.service", "memory_high": "80M", "memory_max": "100M"},
    ]}
    services = {"app.service": service("app.service", APP_GROUP),
                "worker.service": service("worker.service", group)}
    snapshot = memory.reconcile(spec, services, {}, root,
                                unit_state=lambda _unit: ("deactivating", "stop-sigterm"))
    assert any(f.startswith("worker.service: application has no cgroup") for f in snapshot.findings)


def test_restart_unit_waiting_out_restartsec_without_a_cgroup_is_not_a_gap(root):
    # 2026-12-04: box-ci-runner.service (Restart=always, RestartSec=60) was listed as
    # activating/auto-restart with no ControlGroup in 199 of 288 samples; each one made
    # emit-service-memory exit 2 as an incomplete sample. No process runs in that state.
    spec: memory.ObservationSpec = {
        "services": [{"unit": "app.service", "memory_high": "80M", "memory_max": "100M"}],
        "observe_only": [{"unit": "runner.service", "reason": "capped by its own slice"}],
    }
    waiting = memory.Service("runner.service", frozenset({"runner.service"}), "loaded", "activating",
                             "simple", "", "static", "", 0, substate="auto-restart")
    services = {"app.service": service("app.service", APP_GROUP), "runner.service": waiting}
    snapshot = memory.reconcile(spec, services, {}, root)
    assert snapshot.findings == []
    assert snapshot.rows["runner.service"].state == "inactive"


def test_activating_unit_without_a_cgroup_outside_auto_restart_keeps_the_finding(root):
    spec: memory.ObservationSpec = {
        "services": [{"unit": "app.service", "memory_high": "80M", "memory_max": "100M"}],
        "observe_only": [{"unit": "runner.service", "reason": "capped by its own slice"}],
    }
    starting = memory.Service("runner.service", frozenset({"runner.service"}), "loaded", "activating",
                              "simple", "", "static", "", 0, substate="start-pre")
    services = {"app.service": service("app.service", APP_GROUP), "runner.service": starting}
    snapshot = memory.reconcile(spec, services, {}, root)
    assert "runner.service: activating service has no readable ControlGroup" in snapshot.findings
