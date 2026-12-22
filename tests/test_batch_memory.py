"""Synthetic producer contract and live consumer tests for bounded batch work."""

import json
from dataclasses import replace
from pathlib import Path

import jsonschema
import pytest
import yaml

from infrastructure import check_memory_budget as budget
from infrastructure import systemd_memory as memory


MIB = 1024**2
SCHEMA = Path(__file__).resolve().parents[1] / "infrastructure/contracts/batch-memory.schema.json"
SPEC = {
    "ram_mb": 500, "reserve_fraction": 0.15,
    "max_overcommit_ratio": 2.0, "max_steady_state_fraction": 0.50,
    "services": [{"unit": "app.service", "memory_high": "100M", "memory_max": "140M"}],
}


def declaration(**overrides):
    return {
        "unit": "jobs.slice", "memory_high_mib": 110, "memory_max_mib": 140,
        "memory_swap_max_mib": 20, "members": ["job.service", "example@.service"],
        **overrides,
    }


def payload(groups=None, **overrides):
    return {
        "schema_version": 1, "expected_ram_mib": 500,
        "groups": [declaration()] if groups is None else groups, **overrides,
    }


def write_profile(path, data=None):
    path.write_text(json.dumps(payload() if data is None else data))
    return path


def load(path, application_units=("app.service",)):
    from infrastructure import batch_memory
    return batch_memory.load_batch_profile(path, application_units=application_units)


def schema_validator():
    schema = json.loads(SCHEMA.read_text())
    jsonschema.Draft202012Validator.check_schema(schema)
    return jsonschema.Draft202012Validator(schema)


def test_contract_validates_synthetic_producer_payload(tmp_path):
    from infrastructure import batch_memory
    schema_validator().validate(payload())
    profile = load(write_profile(tmp_path / "profile.json"))
    assert batch_memory.SCHEMA_VERSION == 1
    assert profile.expected_ram_mib == 500
    assert profile.groups[0].member_for(r"example@A\x2dB.service") == "example@.service"
    assert profile.groups[0].member_for("examples@A.service") is None
    assert profile.groups[0].member_for("example.service") is None
    assert profile.groups[0].member_for("example@one.timer") is None
    assert profile.groups[0].member_for("example@@one.service") is None


@pytest.mark.parametrize("data", [
    [], payload(schema_version=2), payload(schema_version=True),
    payload(expected_ram_mib=0), payload(expected_ram_mib=True), payload(expected_ram_mib="500"),
    payload(extra=True), {"schema_version": 1, "groups": [declaration()]}, payload(groups=[]),
    payload(groups={}), payload(groups=[declaration(extra=False)]),
    payload(groups=[{k: v for k, v in declaration().items() if k != "memory_swap_max_mib"}]),
    payload(groups=[declaration(memory_high_mib=0)]),
    payload(groups=[declaration(memory_max_mib="infinity")]),
    payload(groups=[declaration(memory_max_mib=0)]),
    payload(groups=[declaration(memory_swap_max_mib=-1)]),
    payload(groups=[declaration(memory_swap_max_mib=True)]),
    payload(groups=[declaration(unit="/foo.slice")]),
    payload(groups=[declaration(unit="--help.slice")]),
    payload(groups=[declaration(unit="system.slice")]),
    payload(groups=[declaration(unit="-.slice")]),
    payload(groups=[declaration(unit="foo.slice\n")]),
    payload(groups=[declaration(members=[])]),
    payload(groups=[declaration(members=["job.service", "job.service"])]),
    payload(groups=[declaration(members=["../job.service"])]),
    payload(groups=[declaration(members=["job*.service"])]),
    payload(groups=[declaration(members=["job@*.service"])]),
    payload(groups=[declaration(members=["job@@x.service"])]),
    payload(groups=[declaration(members=["job.timer"])]),
    payload(groups=[declaration(members=["job.service\n"])]),
    payload(groups=[declaration(), declaration()]),
])
def test_contract_rejects_structurally_invalid_data(tmp_path, data):
    assert not schema_validator().is_valid(data)
    with pytest.raises(ValueError):
        load(write_profile(tmp_path / "profile.json", data))


@pytest.mark.parametrize("groups,match", [
    ([declaration(memory_high_mib=141)], "memory_high_mib"),
    ([declaration(unit="jobs.slice"), declaration(unit="jobs.slice", members=["else.service"])], "jobs.slice"),
    ([declaration(), declaration(unit="other.slice", members=["job.service"])], "job.service"),
    ([declaration(), declaration(unit="other.slice", members=["example@.service"])], "example@.service"),
    ([declaration(members=["example@.service", "example@abc.service"])], "example@abc.service"),
    ([declaration(), declaration(unit="other.slice", members=["example@abc.service"])], "example@abc.service"),
    ([declaration(), declaration(unit="jobs-other.slice", members=["else.service"])], "jobs-other.slice"),
    ([declaration(members=["app.service"])], "application"),
    ([declaration(members=["app@.service"])], "application"),
])
def test_consumer_rejects_relationships_not_expressible_by_schema(tmp_path, groups, match):
    data = payload(groups=groups)
    assert schema_validator().is_valid(data)
    with pytest.raises(ValueError, match=match):
        load(write_profile(tmp_path / "profile.json", data), ("app.service", "app@one.service"))


def test_absent_profile_is_the_only_fallback(tmp_path):
    path = tmp_path / "profile.json"
    assert load(path) is None
    path.symlink_to(tmp_path / "no-such-target")
    with pytest.raises(ValueError, match="batch profile"):
        load(path)
    path.unlink()
    path.mkdir()
    with pytest.raises(ValueError, match="batch profile"):
        load(path)


@pytest.mark.parametrize("contents", [
    "", "{", b"\xff", '{"schema_version": 1, "schema_version": 1, "expected_ram_mib": 500, "groups": []}',
])
def test_present_bad_profile_is_an_error(tmp_path, contents):
    path = tmp_path / "profile.json"
    path.write_bytes(contents if isinstance(contents, bytes) else contents.encode())
    with pytest.raises(ValueError, match="batch profile"):
        load(path)


def test_unreadable_profile_is_an_error(tmp_path, monkeypatch):
    path = write_profile(tmp_path / "profile.json")
    original = Path.read_text

    def read_text(candidate, *args, **kwargs):
        if candidate == path:
            raise PermissionError("synthetic read denial")
        return original(candidate, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_text)
    with pytest.raises(ValueError, match="synthetic read denial"):
        load(path)


def cgroup(root, group, *, anon=0, swap=0, charge=None, pids=""):
    directory = root / group.lstrip("/")
    directory.mkdir(parents=True, exist_ok=True)
    for name, value in {
        "cgroup.procs": pids,
        "cgroup.events": f"populated {int(bool(pids))}\n",
        "memory.stat": f"anon {anon * MIB}\n",
        "memory.swap.current": str(swap * MIB),
        "memory.current": str((anon if charge is None else charge) * MIB),
    }.items():
        (directory / name).write_text(value)
    return directory


def slice_state(path="/jobs.slice", **overrides):
    fields = {
        "unit": "jobs.slice", "load": "loaded", "active": "active",
        "group": path, "memory_high": str(110 * MIB), "memory_max": str(140 * MIB),
        "memory_swap_max": str(20 * MIB),
    }
    return memory.Slice(**(fields | overrides))


def service(unit, path="", *, names=(), kind="oneshot", slice_unit="jobs.slice",
            active="inactive", load_state="loaded"):
    return memory.Service(
        unit, frozenset((unit, *names)), load_state, active, kind, path, "static",
        str(100 * MIB), 0, slice_unit=slice_unit,
    )


@pytest.fixture
def environment(tmp_path):
    root = tmp_path / "cgroups"
    cgroup(root, "/")
    cgroup(root, "/app.service", anon=85, swap=5, charge=100, pids="41")
    leaf = cgroup(root, "/jobs.slice", anon=18, swap=3)
    for name, value in {"memory.high": 110, "memory.max": 140, "memory.swap.max": 20}.items():
        (leaf / name).write_text(str(value * MIB))
    job_path = "/jobs.slice/job.service"
    cgroup(root, job_path, anon=10, swap=2, pids="42")
    app = service("app.service", "/app.service", kind="simple", active="active", slice_unit="system.slice")
    job = service("job.service", job_path, active="activating")
    probe = service("example@batch-memory-validation.service")
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal: 512000 kB\n")
    return root, {app.unit: app, job.unit: job, probe.unit: probe}, meminfo


def reconcile(environment, tmp_path, *, data=None, slices=None, spec=SPEC, pauses=None):
    root, services, _ = environment
    if slices is None:
        slices = {"jobs.slice": slice_state()}
    profile = load(write_profile(tmp_path / "profile.json", data), ())
    inventory = {
        name: service for name, service in services.items()
        if name != "example@batch-memory-validation.service" or name in profile.template_probes
    }
    return memory.reconcile(
        spec, inventory, pauses or {}, root, profile=profile, slices=slices,
    )


def test_finite_group_charges_max_and_swap_once_with_an_independent_timer(environment, tmp_path):
    timer_jobs = [
        {"unit": "job.service", "memory_high": "99M", "memory_max": "210M"},
        {"unit": "independent.service", "memory_high": "150M", "memory_max": "170M"},
    ]
    root, services, meminfo = environment
    services["job.service"] = replace(services["job.service"], memory_max=str(210 * MIB))
    services["independent.service"] = service("independent.service", slice_unit="system.slice")
    spec = {**SPEC, "timer_jobs": timer_jobs}
    snapshot = reconcile(environment, tmp_path, spec=spec)
    assert snapshot.application_bytes == 90 * MIB
    assert snapshot.rows["job.service"].classification == "batch"
    assert snapshot.rows["job.service"].working_set_bytes == 12 * MIB
    assert not snapshot.admission_findings
    assert budget.admission_findings(spec, snapshot, 500) == []
    sample = budget.memory_sample(spec, snapshot, meminfo)
    assert sample["batch_memory"]["reserved_mib"] == 160
    assert sample["batch_memory"]["required_mib"] == 330
    assert sample["batch_memory"]["headroom_mib"] == 335
    assert sample["batch_memory"]["groups"]["jobs.slice"]["members"] == {"job.service": "job.service"}
    assert "example@batch-memory-validation.service" not in sample["unit_observations"]

    timer_jobs[1]["memory_max"] = "176M"
    assert any("headroom" in item for item in budget.admission_findings(spec, snapshot, 500))
    assert any("headroom" in item for item in budget.memory_sample(spec, snapshot, meminfo)["batch_memory"]["findings"])


@pytest.mark.parametrize("change,find", [
    ({"kind": "simple"}, "Type=oneshot"),
    ({"slice_unit": "system.slice"}, "configured Slice"),
    ({"slice_unit": ""}, "configured Slice"),
    ({"active": "activating", "group": ""}, "ControlGroup"),
    ({"group": "/old.slice/job.service"}, "ControlGroup"),
    ({"group": "/jobs.slice-not-really/job.service"}, "ControlGroup"),
    ({"load": "not-found"}, "loaded"),
])
def test_member_qualification_refuses_bad_loaded_or_live_identity(environment, tmp_path, change, find):
    root, services, _ = environment
    services["job.service"] = replace(services["job.service"], **change)
    other = change.get("group")
    if other:
        cgroup(root, other, pids="45")
    snapshot = reconcile(environment, tmp_path)
    assert any("job.service" in item and find in item for item in snapshot.findings)
    assert budget.admission_findings(SPEC, snapshot, 500)


def test_between_run_members_require_configured_slice_and_stay_unmeasured(environment, tmp_path):
    root, services, _ = environment
    import shutil
    shutil.rmtree(root / "jobs.slice/job.service")
    job = service("job.service")
    services[job.unit] = job
    instance = service(r"example@night\x2dwatch.service")
    services[instance.unit] = instance
    snapshot = reconcile(environment, tmp_path)
    assert not snapshot.findings
    assert snapshot.rows[instance.unit].classification == "batch"
    assert snapshot.rows[instance.unit].state == "between-runs"
    assert snapshot.rows[instance.unit].working_set_bytes is None
    services[instance.unit] = replace(instance, slice_unit="system.slice")
    assert any(instance.unit in item and "configured Slice" in item
               for item in reconcile(environment, tmp_path).findings)


def test_one_member_named_ahead_of_its_install_does_not_refuse_every_deploy(environment, tmp_path):
    import shutil
    root, services, _ = environment
    ahead = "ahead.service"

    def findings(state, members=("job.service", ahead)):
        services[ahead] = state
        snapshot = reconcile(environment, tmp_path, data=payload(groups=[declaration(members=list(members))]))
        return snapshot.batch_reserved_mib, budget.admission_findings(SPEC, snapshot, 500)

    absent = service(ahead, kind="", slice_unit="", load_state="not-found")
    assert findings(absent) == (160, [])
    # Its unit file deleted while it runs: any sign of a process still refuses.
    for live in ({"group": "/jobs.slice/ahead.service"}, {"main_pid": 77}, {"active": "deactivating"}):
        reserved, refusals = findings(replace(absent, **live))
        assert reserved is None and any(f"{ahead}: batch member is not loaded" in item for item in refusals)
    left_behind = cgroup(root, "/jobs.slice/ahead.service", pids="78")
    assert findings(absent)[0] is None
    shutil.rmtree(left_behind)
    # Installed, it must run in the slice and be named.
    assert findings(service(ahead)) == (160, [])
    for refused in (findings(service(ahead, slice_unit="system.slice")), findings(service(ahead), ("job.service",))):
        assert refused[0] is None and any(ahead in item for item in refused[1])


def test_template_probe_must_be_loaded_and_configured_between_runs(environment, tmp_path):
    _, services, _ = environment
    name = "example@batch-memory-validation.service"
    for change in ({"load": "not-found"}, {"kind": "simple"}, {"slice_unit": "system.slice"}):
        services[name] = replace(service(name), **change)
        snapshot = reconcile(environment, tmp_path)
        assert any("example@.service" in item for item in snapshot.findings)


def test_single_alias_matches_canonical_identity_and_two_alias_members_refuse(environment, tmp_path):
    root, services, _ = environment
    job = service("worker.service", "/jobs.slice/worker.service", names=("job.service",), active="activating")
    services[job.unit] = services["job.service"] = job
    (root / "jobs.slice/job.service").rename(root / "jobs.slice/worker.service")
    snapshot = reconcile(environment, tmp_path)
    assert not snapshot.findings
    assert snapshot.observation("job.service").classification == "batch"
    data = payload(groups=[declaration(members=["job.service", "worker.service"])])
    snapshot = reconcile(environment, tmp_path, data=data)
    assert any("multiple batch" in item for item in snapshot.findings)


def test_application_reached_through_alias_cannot_become_batch(environment, tmp_path):
    _, services, _ = environment
    app = replace(services["app.service"], names=frozenset({"app.service", "app-alias.service"}))
    services["app.service"] = services["app-alias.service"] = app
    data = payload(groups=[declaration(members=["job.service", "app-alias.service"])])
    snapshot = reconcile(environment, tmp_path, data=data)
    assert any("application" in item and "app.service" in item for item in snapshot.findings)
    assert snapshot.known_application_bytes == 90 * MIB


@pytest.mark.parametrize("change,find", [
    ({"load": "not-found", "active": "inactive", "group": ""}, "loaded"),
    ({"memory_high": ""}, "MemoryHigh"),
    ({"memory_max": "infinity"}, "MemoryMax"),
    ({"memory_swap_max": str(23 * MIB)}, "MemorySwapMax"),
    ({"memory_swap_max": "infinity"}, "MemorySwapMax"),
    ({"group": "/other.slice"}, "ControlGroup"),
    ({"group": ""}, "ControlGroup"),
])
def test_group_must_be_loaded_with_exact_finite_limits(environment, tmp_path, change, find):
    slices = {"jobs.slice": replace(slice_state(), **change)}
    snapshot = reconcile(environment, tmp_path, slices=slices)
    assert any("jobs.slice" in item and find in item for item in snapshot.findings)
    assert budget.memory_sample(SPEC, snapshot, environment[2])["batch_memory"]["reserved_mib"] is None


@pytest.mark.parametrize("name,reading", [
    ("memory.high", "max"),
    ("memory.max", "max"),
    ("memory.swap.max", "max"),
    ("memory.high", str(109 * MIB)),
    ("memory.max", str(141 * MIB)),
    ("memory.swap.max", "0"),
    ("memory.swap.max", None),
])
def test_active_group_must_match_kernel_limits(environment, tmp_path, name, reading):
    path = environment[0] / "jobs.slice" / name
    if reading is None:
        path.unlink()
    else:
        path.write_text(reading)
    snapshot = reconcile(environment, tmp_path)
    assert any("jobs.slice" in item and name in item for item in snapshot.findings)


@pytest.mark.parametrize("name,reading", [
    ("memory.current", 141 * MIB),
    ("memory.swap.current", 21 * MIB),
    ("memory.current", None),
])
def test_existing_charge_must_fit_its_own_controller_reservation(environment, tmp_path, name, reading):
    path = environment[0] / "jobs.slice" / name
    if reading is None:
        path.unlink()
    else:
        path.write_text(str(reading))
    snapshot = reconcile(environment, tmp_path)
    assert snapshot.batch_reserved_mib is None
    assert any(name in item for item in snapshot.findings)


def test_replaced_slice_between_kernel_limits_and_inventory_loses_reservation(environment, tmp_path, monkeypatch):
    import shutil
    root = environment[0]
    actual_scan = memory._unowned_cgroups

    def replace_before_inventory(*args):
        old = tmp_path / "old-jobs.slice"
        (root / "jobs.slice").rename(old)
        shutil.copytree(old, root / "jobs.slice")
        return actual_scan(*args)

    monkeypatch.setattr(memory, "_unowned_cgroups", replace_before_inventory)
    snapshot = reconcile(environment, tmp_path)
    assert snapshot.batch_reserved_mib is None
    assert any("replaced" in item for item in snapshot.findings)


def test_legacy_timer_capacity_uses_same_byte_headroom_in_all_modes(environment, tmp_path, monkeypatch, capsys):
    import shutil
    root, services, _ = environment
    shutil.rmtree(root / "jobs.slice")
    services["job.service"] = service("job.service", slice_unit="system.slice")
    services["app.service"] = replace(services["app.service"], memory_max=str(140 * MIB))
    leaf = cgroup(root, "/retained.slice")
    (leaf / "memory.swap.current").write_text(str(100 * MIB + 1))
    args = systemd_double(tmp_path, environment, monkeypatch)
    (tmp_path / "profile.json").unlink()
    spec = {**SPEC, "timer_jobs": [{"unit": "job.service", "memory_high": "125M", "memory_max": "235M"}]}
    services["job.service"] = replace(services["job.service"], memory_max=str(235 * MIB))
    (tmp_path / "budget.yaml").write_text(yaml.safe_dump(spec))
    props = {"MemoryHigh": str(100 * MIB), "MemoryMax": str(140 * MIB),
             "ActiveEnterTimestampMonotonic": "0", "ActiveState": "active"}
    monkeypatch.setattr(budget, "systemd_show", lambda _unit, prop: props[prop])
    monkeypatch.setattr(budget, "update_peak_marks", lambda *a: None)
    monkeypatch.setattr(budget, "_DROPIN_ROOT", tmp_path / "dropins")
    for mode in ("--preflight", "--sample", "--installed"):
        monkeypatch.setattr("sys.argv", [*args, mode])
        result = budget.main()
        output = capsys.readouterr()
        if mode == "--sample":
            assert any("timer-job caps total" in f for f in json.loads(output.out)["admission_findings"])
        else:
            assert result == 1
            assert "timer-job caps total" in output.err


def test_loaded_inactive_slice_can_reserve_its_bound_between_runs(environment, tmp_path):
    root, services, _ = environment
    import shutil
    shutil.rmtree(root / "jobs.slice")
    services["job.service"] = service("job.service")
    snapshot = reconcile(
        environment, tmp_path, slices={"jobs.slice": slice_state("", active="inactive")},
    )
    assert not snapshot.findings
    assert budget.memory_sample(SPEC, snapshot, environment[2])["batch_memory"]["reserved_mib"] == 160


def test_retained_swap_consumes_batch_headroom_to_the_byte(environment, tmp_path):
    root, _, meminfo = environment
    leaf = cgroup(root, "/retained.slice")
    # 425 MiB reserve-adjusted ceiling less 90 MiB application and 160 MiB batch.
    (leaf / "memory.swap.current").write_text(str(175 * MIB + 4096))
    snapshot = reconcile(environment, tmp_path)
    assert not snapshot.findings
    assert snapshot.batch_reserved_mib == 160
    assert budget.batch_capacity(SPEC, snapshot, 500).headroom_bytes == 160 * MIB - 4096
    assert any("headroom" in item for item in budget.admission_findings(SPEC, snapshot, 500))
    sample = budget.memory_sample(SPEC, snapshot, meminfo)
    assert sample["sampled_admission_working_set_bytes"] == 265 * MIB + 4096
    assert any("T1-8" in item for item in sample["admission_findings"])


def test_unbounded_outer_sample_includes_retained_charge_once_and_excludes_platform_file_cache(
    environment, tmp_path,
):
    root, services, meminfo = environment
    system_slice = cgroup(root, "/system.slice", anon=100, swap=5, charge=450)
    (root / "app.service").rename(system_slice / "app.service")
    services["app.service"] = replace(services["app.service"], group="/system.slice/app.service")
    snapshot = reconcile(environment, tmp_path)
    assert not budget.admission_findings(SPEC, snapshot, 500)
    sample = budget.memory_sample(SPEC, snapshot, meminfo)
    assert sample["schema_version"] == 3
    assert sample["known_application_mib"] == 90
    assert sample["total_mib"] == 105
    assert sample["batch_memory"]["headroom_mib"] == 320
    assert all(cut["working_sets"] == {"/system.slice": 105 * MIB} for cut in sample["admission_cuts"])


def test_retained_charge_also_reduces_the_raw_charge_headroom(environment, tmp_path):
    root, _, _ = environment
    (root / "app.service/memory.current").write_text(str(300 * MIB))
    leaf = cgroup(root, "/retained.slice")
    (leaf / "memory.swap.current").write_text(str(40 * MIB + 4096))
    snapshot = reconcile(environment, tmp_path)
    assert budget.batch_capacity(SPEC, snapshot, 500).headroom_bytes == 160 * MIB - 4096
    assert any("headroom" in item for item in budget.admission_findings(SPEC, snapshot, 500))


def test_group_owns_retained_charge_but_direct_processes_remain_unowned(environment, tmp_path):
    root, _, _ = environment
    assert not reconcile(environment, tmp_path).findings
    (root / "jobs.slice/cgroup.procs").write_text("42")
    snapshot = reconcile(environment, tmp_path)
    assert any("jobs.slice" in item and "unowned" in item for item in snapshot.findings)


@pytest.mark.parametrize("case", ["unowned-process", "unowned-charge", "other-service", "known-infra"])
def test_group_never_hides_undeclared_descendants(environment, tmp_path, case):
    root, services, _ = environment
    spec = SPEC
    if case.startswith("unowned"):
        path = "/jobs.slice/stray.scope"
        cgroup(root, path, anon=3, pids="44" if case == "unowned-process" else "")
    else:
        path = "/jobs.slice/stray.service"
        cgroup(root, path, pids="44")
        services["stray.service"] = service("stray.service", path, active="activating")
        if case == "known-infra":
            spec = {**SPEC, "infrastructure_services": [{"unit": "stray.service", "reason": "test"}]}
    snapshot = reconcile(environment, tmp_path, spec=spec)
    assert any("stray" in item for item in snapshot.findings)
    assert budget.admission_findings(spec, snapshot, 500)


def test_unknown_workload_outside_group_and_steady_and_reserve_guards_still_refuse(environment, tmp_path):
    root, services, _ = environment
    cgroup(root, "/app.service", anon=245, swap=6, charge=300, pids="41")
    cgroup(root, "/extra.service", anon=1, pids="44")
    services["extra.service"] = service("extra.service", "/extra.service", active="activating")
    data = payload(groups=[declaration(memory_max_mib=180)])
    (root / "jobs.slice/memory.max").write_text(str(180 * MIB))
    snapshot = reconcile(environment, tmp_path, data=data, slices={
        "jobs.slice": slice_state(memory_max=str(180 * MIB)),
    })
    reports = budget.admission_findings(SPEC, snapshot, 500)
    assert any("extra.service" in item for item in reports)
    assert any("steady-state working set exceeds 250 MiB" in item for item in reports)
    assert any("headroom" in item for item in reports)


def test_legacy_charge_headroom_remains_a_bound_with_profile(environment, tmp_path):
    root, _, _ = environment
    (root / "app.service/memory.current").write_text(str(348 * MIB))
    snapshot = reconcile(environment, tmp_path)
    assert budget.memory_sample(SPEC, snapshot, environment[2])["batch_memory"]["headroom_mib"] == 152
    assert any("headroom" in item for item in budget.admission_findings(SPEC, snapshot, 500))


def test_missing_application_charge_remains_unknown_with_profile(environment, tmp_path):
    root, _, _ = environment
    (root / "app.service/memory.current").unlink()
    snapshot = reconcile(environment, tmp_path)
    assert any("memory.current" in item for item in snapshot.findings)
    sample = budget.memory_sample(SPEC, snapshot, environment[2])
    assert sample["batch_memory"]["headroom_mib"] is None


def test_invalid_profile_never_generates_complete_sample_or_admission(environment, tmp_path, monkeypatch, capsys):
    root, _, meminfo = environment
    profile = tmp_path / "invalid.json"
    profile.write_text("{}")
    spec = tmp_path / "budget.yaml"
    spec.write_text(yaml.safe_dump(SPEC))
    monkeypatch.setattr(budget, "load_workload_pauses", lambda: {})
    monkeypatch.setattr(budget, "capture", lambda *a, **kw: pytest.fail("bad profile reached capture"))
    common = ["checker", "--batch-profile", str(profile), "--budget", str(spec),
              "--cgroup-root", str(root), "--meminfo", str(meminfo)]
    monkeypatch.setattr("sys.argv", [*common, "--sample"])
    assert budget.main() == 0
    reading = json.loads(capsys.readouterr().out)
    assert reading["total_mib"] is None
    assert reading["batch_memory"]["reserved_mib"] is None
    assert not reading["coverage_complete"]
    monkeypatch.setattr("sys.argv", [*common, "--preflight"])
    assert budget.main() == 1
    assert "batch profile" in capsys.readouterr().err


def test_explicit_profile_overrides_only_declared_ram_in_cli(tmp_path, monkeypatch, capsys):
    profile = write_profile(tmp_path / "profile.json")
    spec = tmp_path / "budget.yaml"
    spec.write_text(yaml.safe_dump({**SPEC, "ram_mb": 245, "max_overcommit_ratio": 1.0}))
    monkeypatch.setattr("sys.argv", ["checker", "--declared", "--batch-profile", str(profile), "--budget", str(spec)])
    assert budget.main() == 0
    output = capsys.readouterr().out
    assert "RAM 500 MB, reserve 15%" in output
    assert "max overcommit 1.00x" in output
    assert "limit 50%" in output


def systemd_double(tmp_path, environment, monkeypatch, *, listed_extra=(), installed_extra=(), dropins=()):
    """Exercise the real systemctl parsing and filesystem reconciliation."""
    root, services, meminfo = environment
    profile = write_profile(tmp_path / "profile.json")
    spec = tmp_path / "budget.yaml"
    spec.write_text(yaml.safe_dump(SPEC))
    unit_path = tmp_path / "systemd units"
    unit_path.mkdir()
    for name in dropins:
        (unit_path / f"{name}.d").mkdir()

    def command(*args):
        if args[1] == "list-units":
            return "\n".join(f"{name} loaded inactive dead Fixture" for name
                             in ("app.service", "job.service", *listed_extra))
        if args[1] == "list-unit-files":
            return "\n".join(f"{name} static -" for name in ("example@.service", *installed_extra))
        assert args[1] == "show"
        if "--property=UnitPath" in args:
            return f'"{unit_path}" "{tmp_path / "optional-missing"}"\n'
        names = args[args.index("--") + 1:]
        if names == ("jobs.slice",):
            selected = slice_state()
            return (
                f"Id={selected.unit}\nLoadState={selected.load}\nActiveState={selected.active}\n"
                f"ControlGroup={selected.group}\nMemoryHigh={selected.memory_high}\n"
                f"MemoryMax={selected.memory_max}\nMemorySwapMax={selected.memory_swap_max}\n"
            )
        output = []
        for name in names:
            item = services[name]
            output.append(
                f"Id={item.unit}\nNames={' '.join(item.names)}\nLoadState={item.load}\n"
                f"ActiveState={item.active}\nType={item.kind}\nControlGroup={item.group}\n"
                f"UnitFileState={item.enablement}\nMemoryMax={item.memory_max}\n"
                f"Slice={item.slice_unit}\nMainPID={item.main_pid}\n"
                f"MemoryHigh={item.memory_high}\nNeedDaemonReload={item.need_daemon_reload}\n"
                f"FragmentPath={item.fragment}\nDropInPaths={item.drop_in_paths}"
            )
        return "\n\n".join(output)

    monkeypatch.setattr(memory, "_command", command)
    monkeypatch.setattr(budget, "load_workload_pauses", lambda: {})
    return ["checker", "--batch-profile", str(profile), "--budget", str(spec),
            "--cgroup-root", str(root), "--meminfo", str(meminfo)]


@pytest.mark.parametrize("inventory", ["loaded", "installed"])
def test_real_instance_with_probe_name_is_not_suppressed(environment, tmp_path, monkeypatch, capsys, inventory):
    _, services, _ = environment
    probe = "example@batch-memory-validation.service"
    services[probe] = replace(services[probe], slice_unit="system.slice")
    fallback = "example@batch-memory-validation-2.service"
    services[fallback] = service(fallback)
    kwargs = {"listed_extra" if inventory == "loaded" else "installed_extra": (probe,)}
    args = systemd_double(tmp_path, environment, monkeypatch, **kwargs)
    monkeypatch.setattr("sys.argv", [*args, "--sample"])
    assert budget.main() == 0
    reading = json.loads(capsys.readouterr().out)
    assert probe in reading["unit_observations"]
    assert any(probe in item and "configured Slice" in item for item in reading["batch_memory"]["findings"])
    assert reading["batch_memory"]["reserved_mib"] is None


def test_capture_checks_config_for_installed_between_run_instance_override(environment, tmp_path, monkeypatch, capsys):
    _, services, _ = environment
    name = "example@override.service"
    services[name] = service(name, slice_unit="system.slice")
    args = systemd_double(tmp_path, environment, monkeypatch, installed_extra=(name,))
    monkeypatch.setattr("sys.argv", [*args, "--preflight"])
    assert budget.main() == 1
    assert f"{name}: configured Slice" in capsys.readouterr().err


def test_capture_sample_and_admission_use_same_validated_slice(environment, tmp_path, monkeypatch, capsys):
    root, _, _ = environment
    args = systemd_double(tmp_path, environment, monkeypatch)
    monkeypatch.setattr("sys.argv", [*args, "--sample"])
    assert budget.main() == 0
    reading = json.loads(capsys.readouterr().out)
    assert reading["coverage_complete"]
    assert reading["batch_memory"]["reserved_mib"] == 160
    assert not reading["batch_memory"]["findings"]
    assert "example@batch-memory-validation.service" not in reading["unit_observations"]
    monkeypatch.setattr("sys.argv", [*args, "--preflight"])
    assert budget.main() == 0

    (root / "jobs.slice/memory.max").write_text("max")
    assert budget.main() == 1
    assert "memory.max" in capsys.readouterr().err
    monkeypatch.setattr("sys.argv", [*args, "--sample"])
    assert budget.main() == 0
    reading = json.loads(capsys.readouterr().out)
    assert not reading["coverage_complete"]
    assert reading["batch_memory"]["reserved_mib"] is None
    assert any("memory.max" in item for item in reading["batch_memory"]["findings"])


def test_profile_does_not_approve_wrong_pause_state(environment, tmp_path):
    from infrastructure.workload_pauses import WorkloadPause
    pauses = {"job.service": WorkloadPause(None, "synthetic-ref", "paused")}
    snapshot = reconcile(environment, tmp_path, pauses=pauses)
    assert any("declared pause does not match" in finding
               for finding in budget.admission_findings(SPEC, snapshot, 500))


def test_two_disjoint_groups_reserve_independent_caps(environment, tmp_path):
    root, services, meminfo = environment
    services["other.service"] = service("other.service", slice_unit="other.slice")
    data = payload(groups=[
        declaration(),
        declaration(unit="other.slice", memory_high_mib=60, memory_max_mib=90,
                    memory_swap_max_mib=0, members=["other.service"]),
    ])
    slices = {
        "jobs.slice": slice_state(),
        "other.slice": slice_state(
            "", unit="other.slice", active="inactive", memory_high=str(60 * MIB),
            memory_max=str(90 * MIB), memory_swap_max="0",
        ),
    }
    snapshot = reconcile(environment, tmp_path, data=data, slices=slices)
    assert budget.admission_findings(SPEC, snapshot, 500) == []
    assert budget.memory_sample(SPEC, snapshot, meminfo)["batch_memory"]["reserved_mib"] == 250


def test_owner_conflicts_prevent_a_group_from_reporting_verified_reserve(environment, tmp_path):
    _, services, meminfo = environment
    job = services["job.service"]
    services["other.service"] = service("other.service", job.group, active="activating")
    data = payload(groups=[declaration(members=["job.service", "other.service"])])
    snapshot = reconcile(environment, tmp_path, data=data)
    assert any("conflicting owners" in finding for finding in snapshot.findings)
    sample = budget.memory_sample(SPEC, snapshot, meminfo)
    assert sample["batch_memory"]["reserved_mib"] is None


def test_capture_checks_dropin_only_inactive_instance(environment, tmp_path, monkeypatch, capsys):
    _, services, _ = environment
    name = "example@dropin-only.service"
    services[name] = service(name, slice_unit="system.slice")
    args = systemd_double(tmp_path, environment, monkeypatch, dropins=(name,))
    monkeypatch.setattr("sys.argv", [*args, "--preflight"])
    assert budget.main() == 1
    assert f"{name}: configured Slice" in capsys.readouterr().err


def test_a_real_probe_name_override_cannot_validate_the_base_template(
    environment, tmp_path, monkeypatch, capsys,
):
    _, services, _ = environment
    probe = "example@batch-memory-validation.service"
    fallback = "example@batch-memory-validation-2.service"
    services[fallback] = service(fallback, slice_unit="system.slice")
    args = systemd_double(tmp_path, environment, monkeypatch, dropins=(probe,))
    monkeypatch.setattr("sys.argv", [*args, "--sample"])
    assert budget.main() == 0
    reading = json.loads(capsys.readouterr().out)
    assert probe in reading["unit_observations"]
    assert fallback not in reading["unit_observations"]
    assert any("example@.service" in item and "configured Slice" in item
               for item in reading["batch_memory"]["findings"])


def test_installed_health_uses_shared_headroom_and_exposes_membership(environment, tmp_path, monkeypatch, capsys):
    from nousergon_lib import fleet_check_result

    root, _, _ = environment
    (root / "app.service/memory.current").write_text(str(348 * MIB))
    args = systemd_double(tmp_path, environment, monkeypatch)
    props = {
        "MemoryMax": str(140 * MIB), "MemoryHigh": str(100 * MIB),
        "ActiveEnterTimestampMonotonic": "0", "ActiveState": "active",
    }
    monkeypatch.setattr(budget, "systemd_show", lambda _unit, prop: props[prop])
    monkeypatch.setattr(budget, "update_peak_marks", lambda *a: None)
    monkeypatch.setattr(budget, "_DROPIN_ROOT", tmp_path / "dropins")
    reports = []
    monkeypatch.setattr(fleet_check_result, "emit_result", lambda **result: reports.append(result))
    monkeypatch.setattr("sys.argv", [*args, "--emit-check", "--dry-run"])
    assert budget.main() == 1
    assert "timer-job caps total 160 MiB" in capsys.readouterr().err
    details = {finding["key"]: finding["detail"] for finding in reports[0]["findings"]}
    assert reports[0]["status"] == fleet_check_result.STATUS_ERROR
    assert "160 MiB required against 152 MiB available" in details["batch headroom"]
    assert "job.service" in details["jobs.slice"]


# Running batch members are load inside the slice reserve (alpha-engine-config-I15079, option A).

def test_member_that_started_after_listing_is_covered_by_the_slice(environment, tmp_path):
    root, services, _ = environment
    services["job.service"] = service("job.service")  # listed between runs, no ControlGroup
    snapshot = reconcile(environment, tmp_path)
    assert snapshot.findings == []
    assert budget.admission_findings(SPEC, snapshot, 500) == []



def test_member_waiting_out_restart_sec_is_not_a_live_member(environment, tmp_path):
    """Restart=on-failure one-shot between retries: activating/auto-restart, no process, no cgroup.

    Measured 2026-12-07T16:50Z: llm-capability-probe.service (RestartSec=1h) in
    this state refused the Gen drill as "live batch member has no ControlGroup".
    """
    _, services, _ = environment
    services["job.service"] = memory.Service(
        "job.service", frozenset({"job.service"}), "loaded", "activating", "oneshot", "", "static",
        str(100 * MIB), 0, substate="auto-restart", slice_unit="jobs.slice",
    )
    snapshot = reconcile(environment, tmp_path)
    assert snapshot.findings == []
    assert budget.admission_findings(SPEC, snapshot, 500) == []


def test_member_with_a_process_but_no_cgroup_still_refuses(environment, tmp_path):
    _, services, _ = environment
    services["job.service"] = memory.Service(
        "job.service", frozenset({"job.service"}), "loaded", "activating", "oneshot", "", "static",
        str(100 * MIB), 4242, substate="auto-restart", slice_unit="jobs.slice",
    )
    snapshot = reconcile(environment, tmp_path)
    assert any("live batch member has no ControlGroup" in item for item in snapshot.findings)

def test_member_starting_or_exiting_between_samples_is_not_a_refusal(environment, tmp_path, monkeypatch):
    root, _, _ = environment
    job = root / "jobs.slice/job.service"
    real_read = memory.read_working_set

    def churn(path):
        if path.name == "app.service":
            (job / "cgroup.events").write_text("populated 0\n")
            cgroup(root, r"/jobs.slice/example@night.service", pids="77")
        return real_read(path)

    monkeypatch.setattr(memory, "read_working_set", churn)
    snapshot = reconcile(environment, tmp_path)
    assert snapshot.findings == []
    assert snapshot.admission_working_set_bytes is not None


def test_undeclared_cgroup_appearing_in_the_slice_still_refuses(environment, tmp_path, monkeypatch):
    root, _, _ = environment
    real_read = memory.read_working_set

    def stray(path):
        if path.name == "app.service":
            cgroup(root, "/jobs.slice/stray.service", pids="78")
        return real_read(path)

    monkeypatch.setattr(memory, "read_working_set", stray)
    snapshot = reconcile(environment, tmp_path)
    assert any("children changed" in item for item in snapshot.findings)
    assert budget.admission_findings(SPEC, snapshot, 500)


# ── Live-mode release-capped one-shots reserve their loaded cap in batch headroom ─
ONESHOT = "deploy.service"
LIVE_SPEC = {**SPEC, "release_capped": [{
    "unit": ONESHOT, "owner": "release config deploy.caps", "oneshot": True,
    "reason": "release deploy one-shot; caps set by its unit file"}]}


def live_oneshot(units, maximum=100, *, active="inactive", path="", root=None):
    """The one-shot as systemd reports it after a good reload: its unit file on
    disk (and, running, its cgroup) carries the same caps as the loaded unit."""
    loaded = maximum if isinstance(maximum, str) else str(maximum * MIB)
    on_disk = "60M" if isinstance(maximum, str) else f"{maximum}M"
    fragment = units / ONESHOT
    fragment.write_text(f"[Service]\nType=oneshot\nMemoryHigh=80M\nMemoryMax={on_disk}\n")
    if root is not None and path:
        (root / path.lstrip("/") / "memory.max").write_text(f"{loaded}\n")
        (root / path.lstrip("/") / "memory.high").write_text(f"{80 * MIB}\n")
    return replace(service(ONESHOT, path, slice_unit="system.slice", active=active),
                   memory_max=loaded, memory_high=str(80 * MIB), need_daemon_reload="no",
                   fragment=str(fragment))


@pytest.fixture
def units(tmp_path_factory):
    return tmp_path_factory.mktemp("units")


def test_live_oneshot_cap_enters_batch_required(environment, tmp_path, units):
    """A live row has no number in the budget; without its loaded cap in `required`
    a running deploy build could take headroom the batch check never counted."""
    root, services, meminfo = environment
    cgroup(root, "/deploy.service", anon=4, swap=0, pids="77")
    services[ONESHOT] = live_oneshot(units, active="active", path="/deploy.service", root=root)
    snapshot = reconcile(environment, tmp_path, spec=LIVE_SPEC)
    assert snapshot.rows[ONESHOT].classification == "release-capped"
    assert budget.batch_capacity(LIVE_SPEC, snapshot, 500).required_bytes == (160 + 100) * MIB
    assert budget.memory_sample(LIVE_SPEC, snapshot, meminfo)["batch_memory"]["required_mib"] == 260
    assert budget.admission_findings(LIVE_SPEC, snapshot, 500) == []


def test_inactive_loaded_oneshot_reserves(environment, tmp_path, units):
    """Its timer can start it at any moment, so between runs it still reserves."""
    _, services, _ = environment
    services[ONESHOT] = live_oneshot(units)
    snapshot = reconcile(environment, tmp_path, spec=LIVE_SPEC)
    assert snapshot.rows[ONESHOT].state == "between-runs"
    assert budget.batch_capacity(LIVE_SPEC, snapshot, 500).required_bytes == (160 + 100) * MIB


def test_live_oneshot_cap_over_headroom_refuses(environment, tmp_path, units):
    _, services, meminfo = environment
    services[ONESHOT] = live_oneshot(units, 200)
    snapshot = reconcile(environment, tmp_path, spec=LIVE_SPEC)
    expected = "timer-job caps total 360 MiB against at most 335 MiB"
    assert any(expected in f for f in budget.admission_findings(LIVE_SPEC, snapshot, 500))
    assert any(expected in f for f in budget.memory_sample(LIVE_SPEC, snapshot, meminfo)["admission_findings"])


def test_live_oneshot_unknown_cap_leaves_batch_required_unknown(environment, tmp_path, units):
    _, services, _ = environment
    services[ONESHOT] = live_oneshot(units, "infinity")
    snapshot = reconcile(environment, tmp_path, spec=LIVE_SPEC)
    capacity = budget.batch_capacity(LIVE_SPEC, snapshot, 500)
    assert capacity.required_bytes is None
    assert f"release cap unknown: {ONESHOT}: one-shot cap: batch headroom unverified" in capacity.findings


def test_infinity_live_cap_breaches_in_preflight_installed_and_sample(environment, tmp_path, monkeypatch, capsys,
                                                                      units):
    """One code path: the real systemctl parsing, then each mode's verdict. A stopped
    one-shot at infinity holds no memory, so only this rule can catch it."""
    _, services, _ = environment
    services[ONESHOT] = live_oneshot(units, "infinity")
    args = systemd_double(tmp_path, environment, monkeypatch)
    (tmp_path / "budget.yaml").write_text(yaml.safe_dump(LIVE_SPEC))
    props = {"MemoryHigh": str(100 * MIB), "MemoryMax": str(140 * MIB),
             "ActiveEnterTimestampMonotonic": "0", "ActiveState": "active"}
    monkeypatch.setattr(budget, "systemd_show", lambda _unit, prop: props[prop])
    monkeypatch.setattr(budget, "update_peak_marks", lambda *a: None)
    monkeypatch.setattr(budget, "_DROPIN_ROOT", tmp_path / "dropins")
    reason = f"release cap unknown: {ONESHOT}: loaded MemoryMax: infinity"
    for mode in ("--preflight", "--sample", "--installed"):
        monkeypatch.setattr("sys.argv", [*args, mode])
        result = budget.main()
        output = capsys.readouterr()
        if mode == "--sample":
            assert reason in json.loads(output.out)["admission_findings"]
        elif mode == "--preflight":
            assert result == 1 and f"memory admission refused: {reason}" in output.err
        else:
            assert result == 1 and f"BREACH: {reason}" in output.err
            # One breach per unknown cap: the batch check's line for the same unit is not repeated.
            assert output.err.count(f"BREACH: release cap unknown: {ONESHOT}") == 1
            assert "release-cap-unknown" in output.err


# ── An installed one-shot that declares its own cap needs no budget row ───────
# 2026-12-21 22:26Z: three health-ping one-shots installed from another
# repository (no budget row) refused every dashboard deploy as "one-shot has no
# peak/headroom declaration". A unit that carries its own finite cap is judged by
# release_cap_verdict() as a live row and its loaded MemoryMax is reserved.
PING = "healthchecks-ok@beat.service"


def self_capped_oneshot(units, monkeypatch, unit=PING, *, maximum="48M", loaded=48 * MIB, reload="no"):
    """An installed one-shot (fragment in a local units dir) whose template sets its caps."""
    monkeypatch.setattr(memory, "_LOCAL_UNITS", (f"{units}/",))
    fragment = units / (unit.split("@")[0] + "@.service" if "@" in unit else unit)
    fragment.write_text(f"[Service]\nType=oneshot\nMemoryHigh=32M\nMemoryMax={maximum}\n")
    return replace(service(unit, slice_unit="system.slice"), memory_max=str(loaded),
                   memory_high=str(32 * MIB), need_daemon_reload=reload, fragment=str(fragment))


def test_installed_oneshot_with_its_own_cap_and_no_row_is_admitted_and_reserved(
        environment, tmp_path, units, monkeypatch):
    _, services, _ = environment
    services[PING] = self_capped_oneshot(units, monkeypatch)
    snapshot = reconcile(environment, tmp_path)
    assert snapshot.rows[PING].classification == "release-capped"
    assert snapshot.self_capped[PING]["oneshot"] is True
    assert snapshot.release_caps[PING].bytes == 48 * MIB
    assert budget.batch_capacity(SPEC, snapshot, 500).required_bytes == (160 + 48) * MIB
    assert budget.admission_findings(SPEC, snapshot, 500) == []


def test_installed_oneshot_with_infinity_memory_max_is_refused_by_name(environment, tmp_path, units, monkeypatch):
    _, services, _ = environment
    services[PING] = self_capped_oneshot(units, monkeypatch, maximum="infinity", loaded="infinity")
    snapshot = reconcile(environment, tmp_path)
    findings = budget.admission_findings(SPEC, snapshot, 500)
    assert f"{PING}: one-shot has no peak/headroom declaration; a point sample cannot establish its peak " \
           "(own unit-file cap loaded MemoryMax: infinity)" in findings
    assert PING not in snapshot.self_capped and PING not in snapshot.release_caps
    assert budget.batch_capacity(SPEC, snapshot, 500).required_bytes == 160 * MIB


def test_installed_oneshot_needing_daemon_reload_is_refused_by_name(environment, tmp_path, units, monkeypatch):
    _, services, _ = environment
    services[PING] = self_capped_oneshot(units, monkeypatch, reload="yes")
    snapshot = reconcile(environment, tmp_path)
    assert any(f.startswith(f"{PING}: one-shot has no peak/headroom declaration") and
               f.endswith("(own unit-file cap NeedDaemonReload: unreloaded)")
               for f in budget.admission_findings(SPEC, snapshot, 500))
    assert PING not in snapshot.self_capped


def test_each_template_instance_reserves_its_own_cap(environment, tmp_path, units, monkeypatch):
    _, services, _ = environment
    other = "healthchecks-ok@deploy.service"
    services[PING] = self_capped_oneshot(units, monkeypatch)
    services[other] = self_capped_oneshot(units, monkeypatch, other)
    snapshot = reconcile(environment, tmp_path)
    assert set(snapshot.self_capped) == {PING, other}
    assert budget.batch_capacity(SPEC, snapshot, 500).required_bytes == (160 + 2 * 48) * MIB
# ── 2026-12-21 22:26Z: Healthchecks ping instances refused every dashboard deploy ─
# ("one-shot has no peak/headroom declaration"). With no row, each instance is
# admitted on its template's loaded caps, judged and reserved per instance.
def test_installed_healthchecks_instance_without_a_row_is_admitted_and_reserved(
        environment, tmp_path, units, monkeypatch):
    committed = yaml.safe_load((Path(__file__).parent.parent / "infrastructure" / "systemd" / "resource-limits"
                                / "budget.yaml").read_text())
    names = ("healthchecks-ok@praxis-beat.service", "healthchecks-ok@praxis-deploy.service")
    assert not {row["unit"] for row in committed["release_capped"]} & set(names)
    _, services, _ = environment
    for name in names:
        services[name] = self_capped_oneshot(units, monkeypatch, name)
    snapshot = reconcile(environment, tmp_path)
    assert all(snapshot.rows[name].classification == "release-capped" for name in names)
    assert set(snapshot.self_capped) == set(names)
    assert budget.batch_capacity(SPEC, snapshot, 500).required_bytes == (160 + 2 * 48) * MIB
    assert budget.admission_findings(SPEC, snapshot, 500) == []


def test_self_capped_oneshots_that_together_exceed_the_room_are_refused(environment, tmp_path, units, monkeypatch):
    """Self-capped units never bypass the total: each fits alone, together they do not."""
    _, services, _ = environment
    names = [f"healthchecks-ok@job{index}.service" for index in range(3)]
    for name in names:
        services[name] = self_capped_oneshot(units, monkeypatch, name, maximum="1G", loaded=1024 * MIB)
    snapshot = reconcile(environment, tmp_path)
    assert set(snapshot.self_capped) == set(names)
    capacity = budget.batch_capacity(SPEC, snapshot, 500)
    assert capacity.required_bytes == (160 + 3 * 1024) * MIB
    assert capacity.headroom_bytes is not None and capacity.required_bytes > capacity.headroom_bytes
    findings = budget.admission_findings(SPEC, snapshot, 500)
    assert any(f.startswith(f"timer-job caps total {160 + 3 * 1024} MiB against at most") and
               "of application headroom" in f for f in findings)
