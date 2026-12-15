from dataclasses import replace
from pathlib import Path

import pytest

from infrastructure import check_memory_budget as budget
from infrastructure import systemd_memory as memory
from infrastructure.workload_pauses import WorkloadPause


MIB = 1024**2


def service(unit, group="", *, state="active", kind="simple", maximum="104857600"):
    return memory.Service(unit, frozenset({unit}), "loaded", state, kind, group, "disabled", maximum, 0)


def cgroup(root, group, *, anon=32, swap=8, processes="142", populated=1):
    directory = root / group.lstrip("/")
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "cgroup.procs").write_text(processes)
    (directory / "cgroup.events").write_text(f"populated {populated}\n")
    (directory / "memory.stat").write_text(f"anon {anon * MIB}\nfile 0\n")
    if swap is not None:
        (directory / "memory.swap.current").write_text(str(swap * MIB))
    return directory


@pytest.fixture
def root(tmp_path: Path):
    cgroup(tmp_path, "/", processes="")
    return tmp_path


SPEC = {"services": [{"unit": "app.service", "memory_max": "100M"}]}


def test_systemd_inventory_preserves_escaped_instance_aliases(monkeypatch):
    canonical = r"systemd-fsck@dev-disk-by\x2duuid-AAAA\x2d0000.service"
    alias = r"systemd-fsck@dev-disk-by\x2duuid-BBBB\x2d1111.service"
    properties = (
        f"Id={canonical}\n"
        r'Names="systemd-fsck@dev-disk-by\\x2duuid-AAAA\\x2d0000.service" '
        r'"systemd-fsck@dev-disk-by\\x2duuid-BBBB\\x2d1111.service"'
        "\nLoadState=loaded\nActiveState=active\nType=oneshot\nMainPID=0\n"
    )

    def command(*args):
        if args[1] == "list-units":
            return f"{canonical} loaded active exited File System Check\n"
        assert canonical in args
        assert alias in args
        return properties

    monkeypatch.setattr(memory, "_command", command)
    services = memory.live_services({alias})
    assert services[canonical] == services[alias]
    assert services[canonical].names == {canonical, alias}


def test_custom_slice_and_alias_deduplication(root):
    group = "/custom.slice/app.service"
    cgroup(root, "/custom.slice", processes="")
    cgroup(root, group)
    resolved = service("app.service", group)
    snapshot = memory.reconcile(SPEC, {"app.service": resolved, "alias.service": resolved}, {}, root)
    assert snapshot.application_bytes == 40 * MIB
    assert snapshot.rows["app.service"].control_group == group
    assert list(snapshot.rows) == ["app.service"]
    assert not snapshot.findings


def test_undeclared_running_service_is_visible_and_blocks_admission(root):
    cgroup(root, "/app.service")
    cgroup(root, "/stray.service", anon=3, swap=4)
    snapshot = memory.reconcile(
        SPEC, {"app.service": service("app.service", "/app.service"),
               "stray.service": service("stray.service", "/stray.service", kind="oneshot")}, {}, root,
    )
    assert snapshot.application_bytes is None
    assert snapshot.rows["stray.service"].working_set_bytes == 7 * MIB
    assert any("stray.service" in finding for finding in snapshot.findings)


def test_missing_swap_remains_unknown(root):
    cgroup(root, "/app.service", swap=None)
    snapshot = memory.reconcile(SPEC, {"app.service": service("app.service", "/app.service")}, {}, root)
    assert snapshot.application_bytes is None
    assert snapshot.rows["app.service"].working_set_bytes is None
    assert any("memory.swap.current" in finding for finding in snapshot.findings)


def test_pause_requires_matching_inactive_systemd_and_absent_cgroup(root):
    stopped = service("app.service", state="inactive")
    snapshot = memory.reconcile(SPEC, {"app.service": stopped}, {}, root)
    assert snapshot.application_bytes is None
    pauses = {"app.service": WorkloadPause(None, "test-approval", "paused")}
    paused = memory.reconcile(SPEC, {"app.service": stopped}, pauses, root)
    assert paused.application_bytes == 0
    assert paused.rows["app.service"].classification == "application"
    assert paused.rows["app.service"].state == "declared-off"
    assert paused.rows["app.service"].memory_max == "104857600"


def test_unowned_nested_scope_blocks_admission_without_double_counting(root):
    cgroup(root, "/app.service")
    cgroup(root, "/app.service/worker", anon=20)
    cgroup(root, "/user.slice", anon=2, processes="")
    cgroup(root, "/user.slice/foreign.scope", anon=2)
    snapshot = memory.reconcile(SPEC, {"app.service": service("app.service", "/app.service")}, {}, root)
    assert snapshot.known_application_bytes == 40 * MIB
    assert any("/user.slice/foreign.scope" in finding for finding in snapshot.findings)
    assert not any("worker" in finding for finding in snapshot.findings)



def test_outer_slice_covers_owned_child_and_residual_once(root):
    cgroup(root, "/slice", anon=432, processes="")
    cgroup(root, "/slice/app.service")
    snapshot = memory.reconcile(
        SPEC, {"app.service": service("app.service", "/slice/app.service")}, {}, root
    )
    assert snapshot.application_bytes == 40 * MIB
    assert snapshot.admission_working_set_bytes == 440 * MIB
    spec = {**SPEC, "ram_mb": 512, "reserve_fraction": 0.15,
            "max_steady_state_fraction": 0.5, "max_overcommit_ratio": 2.0}
    assert any("T1-8" in item for item in budget.admission_findings(spec, snapshot, 512))


def test_moving_parent_counters_preserve_application_and_empty_leaf_measurements(root, monkeypatch):
    parent = cgroup(root, "/system.slice", anon=39, swap=0, processes="")
    cgroup(root, "/system.slice/app.service")
    empty = cgroup(root, "/system.slice/empty.slice", anon=0, swap=0, processes="", populated=0)
    (empty / "memory.swap.current").write_text("4096")
    real_read = memory.read_working_set
    parent_values = iter(range(39 * MIB, 40 * MIB, 4096))

    def moving(path):
        return next(parent_values) if path == parent else real_read(path)

    monkeypatch.setattr(memory, "read_working_set", moving)
    snapshot = memory.reconcile(
        SPEC, {"app.service": service("app.service", "/system.slice/app.service")}, {}, root
    )
    assert not snapshot.findings
    assert snapshot.application_bytes == 40 * MIB
    assert snapshot.rows["/system.slice/empty.slice"].working_set_bytes == 4096
    assert snapshot.admission_working_set_bytes == 39 * MIB + 4096


@pytest.mark.parametrize("evidence", ["populated 1", "populated 3", None])
def test_unowned_leaf_requires_readable_unpopulated_evidence(root, evidence):
    cgroup(root, "/app.service")
    leaf = cgroup(root, "/empty.slice", anon=0, swap=0, processes="", populated=0)
    events = leaf / "cgroup.events"
    if evidence is None:
        events.unlink()
    else:
        events.write_text(evidence)
    snapshot = memory.reconcile(SPEC, {"app.service": service("app.service", "/app.service")}, {}, root)
    assert any("/empty.slice" in item for item in snapshot.findings)


def test_parent_is_resampled_after_service_memory_moves(root, monkeypatch):
    parent = cgroup(root, "/slice", anon=40, swap=0, processes="")
    app = cgroup(root, "/slice/app.service", anon=40, swap=0)
    real_read = memory.read_working_set

    def changing(path):
        if path == app:
            (parent / "memory.stat").write_text(f"anon {80 * MIB}\n")
        return real_read(path)

    monkeypatch.setattr(memory, "read_working_set", changing)
    snapshot = memory.reconcile(SPEC, {"app.service": service("app.service", "/slice/app.service")}, {}, root)
    assert snapshot.application_bytes == 40 * MIB
    assert snapshot.admission_working_set_bytes == 80 * MIB


def test_outer_samples_do_not_claim_to_measure_an_intervening_child_peak(root, monkeypatch):
    # Parent holds 60 MiB plus its application, which grows from 40 to 80
    # and then returns to 40 between the two parent samples.
    parent = cgroup(root, "/slice", anon=100, swap=0, processes="")
    app = cgroup(root, "/slice/app.service", anon=40, swap=0)
    real_read = memory.read_working_set

    def sample(path):
        if path == app:
            (parent / "memory.stat").write_text(f"anon {140 * MIB}\n")
            (app / "memory.stat").write_text(f"anon {80 * MIB}\n")
            value = real_read(app)
            (app / "memory.stat").write_text(f"anon {40 * MIB}\n")
            (parent / "memory.stat").write_text(f"anon {100 * MIB}\n")
            return value
        return real_read(path)

    monkeypatch.setattr(memory, "read_working_set", sample)
    spec = {**SPEC, "ram_mb": 256, "reserve_fraction": 0.15,
            "max_steady_state_fraction": 0.50, "max_overcommit_ratio": 2.0}
    snapshot = memory.reconcile(spec, {"app.service": service("app.service", "/slice/app.service")}, {}, root)
    assert snapshot.application_bytes == 80 * MIB
    assert snapshot.admission_working_set_bytes == 100 * MIB
    assert not budget.admission_findings(spec, snapshot, 256)


def test_cuts_sum_disjoint_roots_before_comparing_sample_totals(root, monkeypatch):
    left = cgroup(root, "/left.slice", anon=120, swap=0, processes="")
    right = cgroup(root, "/right.slice", anon=10, swap=0, processes="")
    app = cgroup(root, "/left.slice/app.service", anon=10, swap=0)
    cgroup(root, "/right.slice/empty.scope", anon=0, swap=0, processes="", populated=0)
    real_read = memory.read_working_set

    def changing(path):
        if path == app:
            (left / "memory.stat").write_text(f"anon {10 * MIB}\n")
            (right / "memory.stat").write_text(f"anon {120 * MIB}\n")
        return real_read(path)

    monkeypatch.setattr(memory, "read_working_set", changing)
    spec = {**SPEC, "ram_mb": 300, "reserve_fraction": 0.15,
            "max_steady_state_fraction": 0.50, "max_overcommit_ratio": 2.0}
    snapshot = memory.reconcile(spec, {"app.service": service("app.service", "/left.slice/app.service")}, {}, root)
    assert not budget.admission_findings(spec, snapshot, 300)
    assert [cut.working_sets for cut in snapshot.admission_cuts] == [
        {"/left.slice": 120 * MIB, "/right.slice": 10 * MIB},
        {"/left.slice": 10 * MIB, "/right.slice": 120 * MIB},
    ]
    assert snapshot.admission_cuts[0].finished_at <= snapshot.admission_cuts[1].started_at


def test_first_outer_cut_over_limit_refuses_after_a_smaller_second_cut(root, monkeypatch):
    parent = cgroup(root, "/slice", anon=165, swap=0, processes="")
    app = cgroup(root, "/slice/app.service", anon=10, swap=0)
    real_read = memory.read_working_set

    def declining(path):
        if path == app:
            (parent / "memory.stat").write_text(f"anon {90 * MIB}\n")
        return real_read(path)

    monkeypatch.setattr(memory, "read_working_set", declining)
    spec = {**SPEC, "ram_mb": 300, "reserve_fraction": 0.15,
            "max_steady_state_fraction": 0.50, "max_overcommit_ratio": 2.0}
    snapshot = memory.reconcile(spec, {"app.service": service("app.service", "/slice/app.service")}, {}, root)
    assert any("T1-8" in item for item in budget.admission_findings(spec, snapshot, 300))
    assert [sum(c.working_sets.values()) // MIB for c in snapshot.admission_cuts] == [165, 90]
    meminfo = root.parent / "meminfo"
    meminfo.write_text("MemTotal: 307200 kB\n")
    assert budget.memory_sample(spec, snapshot, meminfo)["ts"] == snapshot.admission_cuts[0].finished_at


def test_changed_owned_population_invalidates_both_cuts(root, monkeypatch):
    cgroup(root, "/slice", processes="")
    app = cgroup(root, "/slice/app.service")
    real_read = memory.read_working_set

    def exits(path):
        if path == app:
            (app / "cgroup.events").write_text("populated 0\n")
        return real_read(path)

    monkeypatch.setattr(memory, "read_working_set", exits)
    snapshot = memory.reconcile(SPEC, {"app.service": service("app.service", "/slice/app.service")}, {}, root)
    assert snapshot.application_bytes is None
    assert any("population changed" in f for f in snapshot.findings)


def test_manager_scope_may_only_hold_pid_one_through_the_snapshot(root, monkeypatch):
    scope = cgroup(root, "/init.scope", processes="1")
    app = cgroup(root, "/app.service")
    real_read = memory.read_working_set

    def changing(path):
        if path == app:
            (scope / "cgroup.procs").write_text("1 999")
        return real_read(path)

    monkeypatch.setattr(memory, "read_working_set", changing)
    snapshot = memory.reconcile(SPEC, {"app.service": service("app.service", "/app.service")}, {}, root)
    assert any("/init.scope" in item for item in snapshot.findings)


def test_new_child_during_measurement_invalidates_inventory(root, monkeypatch):
    parent = cgroup(root, "/slice", processes="")
    cgroup(root, "/slice/app.service")
    real_read = memory.read_working_set

    def changing(path):
        if path == parent:
            cgroup(root, "/slice/new.scope", processes="333")
        return real_read(path)

    monkeypatch.setattr(memory, "read_working_set", changing)
    snapshot = memory.reconcile(
        SPEC, {"app.service": service("app.service", "/slice/app.service")}, {}, root
    )
    assert snapshot.findings
    assert snapshot.application_bytes is None


def test_alias_only_budget_name_stays_measurable_in_the_record(root, tmp_path):
    cgroup(root, "/real.service")
    canonical = replace(service("real.service", "/real.service"),
                        names=frozenset({"real.service", "app.service"}))
    snapshot = memory.reconcile(SPEC, {"real.service": canonical, "app.service": canonical}, {}, root)
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal: 1024000 kB\n")
    sample = budget.memory_sample({**SPEC, "max_steady_state_fraction": 0.5}, snapshot, meminfo)
    assert sample["units"] == {"app.service": 40}
    assert set(sample["unit_observations"]) == {"real.service"}
    assert snapshot.known_application_bytes == 40 * MIB


def test_back_to_back_operational_oneshots_remain_admission_unknown_between_runs(root):
    cgroup(root, "/app.service")
    task = replace(service("job.service", state="inactive", kind="oneshot"),
                   fragment="/etc/systemd/system/job.service")
    snapshot = memory.reconcile(SPEC, {"app.service": service("app.service", "/app.service"),
                                      "job.service": task}, {}, root)
    assert snapshot.application_bytes == 40 * MIB
    assert snapshot.rows["job.service"].state == "between-runs"
    assert snapshot.rows["job.service"].working_set_bytes is None
    assert any("job.service" in finding for finding in snapshot.admission_findings)


def test_guarded_off_base_absence_never_reports_infinity_as_a_loaded_cap(root, monkeypatch):
    canonical = replace(service("app.service", state="inactive", maximum="infinity"),
                        load="not-found", enablement="")
    monkeypatch.setattr(memory, "verify_pause_guard", lambda unit: None)
    snapshot = memory.reconcile(
        SPEC, {"app.service": canonical}, {"app.service": WorkloadPause(None, "test", "held")}, root
    )
    row = snapshot.observation("app.service")
    assert row is not None
    assert row.state == "declared-off" and row.load_state == "not-found"
    assert row.memory_max is None


def test_admission_refuses_an_over_limit_snapshot_even_when_fully_measured(root):
    cgroup(root, "/app.service", anon=45, swap=6)
    snapshot = memory.reconcile(SPEC, {"app.service": service("app.service", "/app.service")}, {}, root)
    spec = {**SPEC, "ram_mb": 100, "reserve_fraction": 0.15,
            "max_steady_state_fraction": 0.5, "max_overcommit_ratio": 2.0}
    assert snapshot.application_bytes == 51 * MIB
    assert budget.admission_findings(spec, snapshot, 100) == [
        "steady-state working set exceeds 50 MiB (T1-8)"
    ]


def test_active_maintenance_requires_matching_cap_and_loaded_active_unit(root, monkeypatch):
    group = "/app.service"
    cgroup(root, group)
    properties = {"ActiveState": "active", "LoadState": "loaded", "ControlGroup": group,
                  "Names": "app.service alias.service", "MemoryMax": "104857600", "MemoryHigh": "83886080"}
    monkeypatch.setattr(budget, "_CGROUP_ROOT", root)
    monkeypatch.setattr(budget, "systemd_show", lambda _unit, prop: properties[prop])
    spec = {"services": [{"unit": "app.service", "memory_max": "100M", "memory_high": "80M"}]}
    assert not budget.maintenance_findings(spec, ["app.service"], {})
    pause = {"alias.service": WorkloadPause(None, "test-approval", "paused")}
    assert "paused" in budget.maintenance_findings(spec, ["app.service"], pause)[0]
    properties["MemoryMax"] = str(101 * MIB)
    assert "MemoryMax" in budget.maintenance_findings(spec, ["app.service"], {})[0]
    properties["ActiveState"] = "inactive"
    assert "not already active" in budget.maintenance_findings(spec, ["app.service"], {})[0]
    assert "outside" in budget.maintenance_findings(spec, ["unknown.service"], {})[0]


# Running work counts as measured load (alpha-engine-config-I15079, option A).

def busy_box(root, system_mib=100):
    # Synthetic parents carry the hierarchical totals the kernel would report.
    cgroup(root, "/system.slice", anon=system_mib, swap=0, processes="")
    cgroup(root, "/system.slice/app.service")
    cgroup(root, "/system.slice/dash-deploy-19386f6a29a3.scope", anon=60, swap=0)
    cgroup(root, "/user.slice", anon=15, swap=0, processes="")
    cgroup(root, "/user.slice/user-1000.slice", processes="")
    cgroup(root, "/user.slice/user-1000.slice/user@1000.service", anon=10, swap=0)
    cgroup(root, "/user.slice/user-1000.slice/session-c1604.scope", anon=5, swap=0)
    return {
        "app.service": service("app.service", "/system.slice/app.service"),
        "user@1000.service": service("user@1000.service", "/user.slice/user-1000.slice/user@1000.service"),
    }


def test_deploy_scope_and_login_sessions_are_load_not_refusals(root):
    services = busy_box(root)
    snapshot = memory.reconcile(SPEC, services, {}, root)
    assert snapshot.findings == []
    assert snapshot.admission_findings == []
    assert snapshot.rows["/system.slice/dash-deploy-19386f6a29a3.scope"].classification == "load"
    assert snapshot.rows["/user.slice/user-1000.slice"].classification == "load"
    assert snapshot.rows["user@1000.service"].classification == "load"
    # The outer slices are read once each; the running load is inside them.
    assert snapshot.admission_working_set_bytes == (100 + 15) * MIB


def test_running_load_still_has_to_fit_the_headroom(root):
    services = busy_box(root, system_mib=440)
    cgroup(root, "/system.slice/dash-deploy-19386f6a29a3.scope", anon=400, swap=0)
    snapshot = memory.reconcile(SPEC, services, {}, root)
    spec = {**SPEC, "ram_mb": 512, "reserve_fraction": 0.15,
            "max_steady_state_fraction": 0.5, "max_overcommit_ratio": 2.0}
    assert any("T1-8" in item for item in budget.admission_findings(spec, snapshot, 512))


@pytest.mark.parametrize("stray", [
    "/system.slice/run-u42.scope",
    "/system.slice/dash-deploy-NOTHEX.scope",
    "/user.slice/user-1000.slice/stray.scope",
])
def test_work_outside_a_declared_place_still_refuses(root, stray):
    services = busy_box(root)
    cgroup(root, stray, anon=1)
    snapshot = memory.reconcile(SPEC, services, {}, root)
    assert any("stray" in f or "run-u42" in f or "NOTHEX" in f for f in snapshot.findings)
    assert snapshot.admission_working_set_bytes is None


def test_login_load_may_change_population_between_samples(root, monkeypatch):
    services = busy_box(root)
    session = root / "user.slice/user-1000.slice/session-c1604.scope"
    user = root / "user.slice/user-1000.slice/user@1000.service"
    real_read = memory.read_working_set

    def logout(path):
        if path.name == "app.service":
            (session / "cgroup.events").write_text("populated 0\n")
            (user / "cgroup.events").write_text("populated 0\n")
        return real_read(path)

    monkeypatch.setattr(memory, "read_working_set", logout)
    assert memory.reconcile(SPEC, services, {}, root).findings == []


def test_manager_scope_fork_that_settles_is_not_a_refusal(root, monkeypatch):
    scope = cgroup(root, "/init.scope", processes="1")
    app = cgroup(root, "/app.service")
    real_read = memory.read_working_set
    real_settle = memory._settled_processes

    def forks(path):
        if path == app:
            (scope / "cgroup.procs").write_text("1 999")
        return real_read(path)

    def settles(path, direct, permitted):
        (scope / "cgroup.procs").write_text("1")
        return real_settle(path, direct, permitted)

    monkeypatch.setattr(memory, "read_working_set", forks)
    monkeypatch.setattr(memory, "_settled_processes", settles)
    snapshot = memory.reconcile(SPEC, {"app.service": service("app.service", "/app.service")}, {}, root)
    assert snapshot.findings == []


def test_user_slice_direct_processes_are_measured_without_hiding_foreign_children(root):
    services = busy_box(root)
    (root / "user.slice/cgroup.procs").write_text("1234")
    snapshot = memory.reconcile(SPEC, services, {}, root)
    assert not snapshot.findings
    assert snapshot.rows["/user.slice"].classification == "load"
    assert snapshot.admission_working_set_bytes == 115 * MIB
    cgroup(root, "/user.slice/foreign.scope")
    assert memory.reconcile(SPEC, services, {}, root).findings


@pytest.mark.parametrize("persistent", [False, True])
def test_capture_retries_population_race_once_with_fresh_inventory(root, monkeypatch, persistent):
    cgroup(root, "/system.slice", processes="")
    app = cgroup(root, "/system.slice/app.service")
    listings = []
    real_read = memory.read_working_set

    def listing(expected):
        listings.append(expected)
        return {"app.service": service("app.service", "/system.slice/app.service")}

    def race(path):
        if path == app and (persistent or len(listings) == 1):
            events = app / "cgroup.events"
            events.write_text("populated 0\n" if "1" in events.read_text() else "populated 1\n")
        return real_read(path)

    monkeypatch.setattr(memory, "live_services", listing)
    monkeypatch.setattr(memory, "read_working_set", race)
    snapshot = memory.capture(SPEC, {}, root)
    assert len(listings) == 2
    assert bool(snapshot.findings) is persistent
    assert (snapshot.admission_working_set_bytes is None) is persistent


@pytest.mark.parametrize("persistent", [False, True])
def test_capture_retries_unreadable_working_set_without_ignoring_it(root, monkeypatch, persistent):
    app = cgroup(root, "/app.service")
    real_read = memory.read_working_set
    reads = []
    monkeypatch.setattr(memory, "live_services", lambda expected: {
        "app.service": service("app.service", "/app.service"),
    })

    def unreadable(path):
        reads.append(path)
        if path == app and (persistent or len(reads) == 1):
            raise PermissionError("transient read error")
        return real_read(path)

    monkeypatch.setattr(memory, "read_working_set", unreadable)
    snapshot = memory.capture(SPEC, {}, root)
    assert bool(snapshot.findings) is persistent


def test_declared_short_oneshot_is_measured_but_does_not_invent_peak_headroom(root):
    import yaml

    path = Path(__file__).parents[1] / "infrastructure/systemd/resource-limits/budget.yaml"
    declarations = yaml.safe_load(path.read_text())["short_oneshots"]
    assert "codex-tick.service" in {row["unit"] for row in declarations}
    spec = {**SPEC, "short_oneshots": declarations}
    cgroup(root, "/app.service")
    cgroup(root, "/codex-tick.service", anon=7, swap=1)
    services = {
        "app.service": service("app.service", "/app.service"),
        "codex-tick.service": service("codex-tick.service", "/codex-tick.service", kind="oneshot"),
    }
    snapshot = memory.reconcile(spec, services, {}, root)
    assert not snapshot.findings
    assert snapshot.rows["codex-tick.service"].working_set_bytes == 8 * MIB
    assert snapshot.admission_working_set_bytes == 48 * MIB
    assert any("batch reservation" in finding for finding in snapshot.admission_findings)
    services["codex-tick.service"] = replace(services["codex-tick.service"], kind="simple")
    assert memory.reconcile(spec, services, {}, root).findings
    cgroup(root, "/unknown.service")
    services["unknown.service"] = service("unknown.service", "/unknown.service", kind="oneshot")
    assert any("unknown.service" in f for f in memory.reconcile(spec, services, {}, root).findings)
