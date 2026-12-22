"""`release_capped:` units count in T1-1 and must run at exactly their release cap.

WHY (Gen activation, 2026-12-07). The Gen router calls `check_memory_budget.py
--preflight` before every request. Its own units (ne-native-router, -proxy,
-egress-bridge, nous-ergon-gen) carry a MemoryMax that the pinned release unit
file sets, so they cannot be `services:` (the installer would render a drop-in
over the qualified unit) and must not be `observe_only:` (their caps would drop
out of the aggregate). This class counts the declared cap and refuses any
loaded MemoryMax that differs from it.
"""

from __future__ import annotations

import argparse
import os
import shutil
import re
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from infrastructure import check_memory_budget as budget
from infrastructure import systemd_memory as memory


MIB = 1024**2
REPO_ROOT = Path(__file__).parent.parent
BUDGET = REPO_ROOT / "infrastructure" / "systemd" / "resource-limits" / "budget.yaml"
INSTALLER = REPO_ROOT / "infrastructure" / "install-resource-limits.sh"
APP = "app.service"
GEN = "gen.service"


def service(unit, group="", *, state="active", load="loaded", maximum=str(100 * MIB)):
    return memory.Service(unit, frozenset({unit}), load, state, "simple", group, "disabled", maximum, 0)


def cgroup(root, group, *, anon=16, swap=4, processes="142"):
    directory = root / group.lstrip("/")
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "cgroup.procs").write_text(processes)
    (directory / "cgroup.events").write_text("populated 1\n")
    (directory / "memory.stat").write_text(f"anon {anon * MIB}\nfile 0\n")
    (directory / "memory.swap.current").write_text(str(swap * MIB))
    return directory


@pytest.fixture
def root(tmp_path: Path) -> Path:
    cgroup(tmp_path, "/", processes="")
    cgroup(tmp_path, "/app.service")
    return tmp_path


def spec(release_max="60M"):
    # ram 200 MiB, reserve 0.15 -> ceiling 170 MiB; ratio 0.8 -> T1-1 limit 136 MiB.
    return {
        "ram_mb": 200, "reserve_fraction": 0.15, "max_overcommit_ratio": 0.8,
        "max_steady_state_fraction": 0.5,
        "services": [{"unit": APP, "memory_high": "80M", "memory_max": "100M"}],
        "release_capped": [{"unit": GEN, "memory_max": release_max, "reason": "pinned release cap"}],
    }


def running_gen(root, maximum):
    cgroup(root, "/gen.service")
    return service(GEN, "/gen.service", maximum=maximum)


def admit(root, declared_spec, gen):
    services = {APP: service(APP, "/app.service")}
    if gen is not None:
        services[GEN] = gen
    snapshot = memory.reconcile(declared_spec, services, {}, root)
    return snapshot, budget.admission_findings(declared_spec, snapshot, 200)


def test_matching_release_cap_is_admitted_and_counted(root):
    snapshot, findings = admit(root, spec("30M"), running_gen(root, str(30 * MIB)))
    assert findings == []
    assert snapshot.rows[GEN].classification == "release-capped"
    assert snapshot.rows[GEN].working_set_bytes == 20 * MIB


def test_release_caps_count_toward_the_t1_1_aggregate(root):
    # 100M service + 60M release cap = 160 MiB > 136 MiB; the service alone fits.
    _, findings = admit(root, spec("60M"), running_gen(root, str(60 * MIB)))
    assert findings == ["aggregated application, release-capped and retained resume caps exceed 136 MiB (T1-1)"]


def test_an_uninstalled_release_unit_still_reserves_its_cap(root):
    absent = service(GEN, state="inactive", load="not-found", maximum="infinity")
    snapshot, findings = admit(root, spec("30M"), absent)
    assert findings == [] and snapshot.findings == []
    _, findings = admit(root, spec("60M"), absent)
    assert findings == ["aggregated application, release-capped and retained resume caps exceed 136 MiB (T1-1)"]


def test_memory_max_mismatch_refuses(root):
    snapshot, findings = admit(root, spec("30M"), running_gen(root, str(31 * MIB)))
    expected = f"{GEN}: loaded MemoryMax {31 * MIB} bytes differs from the declared release cap {30 * MIB} bytes"
    assert expected in findings
    assert expected in snapshot.findings


@pytest.mark.parametrize("maximum", ["", "infinity"])
def test_missing_or_unbounded_memory_max_refuses(root, maximum):
    _, findings = admit(root, spec("30M"), running_gen(root, maximum))
    assert any(f.startswith(f"{GEN}: loaded MemoryMax is ") for f in findings)


def test_installed_but_stopped_unit_with_a_wrong_cap_refuses(root):
    stopped = service(GEN, state="inactive", maximum="infinity")
    snapshot, findings = admit(root, spec("30M"), stopped)
    assert any(f.startswith(f"{GEN}: loaded MemoryMax is infinity") for f in findings)
    assert snapshot.findings == []  # holds no memory; refused for admission only


def test_unknown_release_unit_refuses(root):
    _, findings = admit(root, spec("30M"), None)
    assert f"{GEN}: no systemd inventory entry" in findings
    _, findings = admit(root, spec("30M"), service(GEN, state="inactive", load="error"))
    assert f"{GEN}: LoadState error, so its release MemoryMax is unknown" in findings


def test_running_without_a_unit_file_refuses(root):
    cgroup(root, "/gen.service")
    orphan = service(GEN, "/gen.service", load="not-found", maximum="infinity")
    _, findings = admit(root, spec("30M"), orphan)
    assert any("running without a loaded unit file" in f for f in findings)


def test_release_capped_units_are_always_queried(root):
    expected = {unit for unit, (category, _) in memory._declared_classes(spec()).items()
                if category in memory._MANDATORY_CLASSES}
    assert GEN in expected


@pytest.mark.parametrize("entry", [
    {"unit": GEN, "memory_max": "infinity", "reason": "r"},
    {"unit": GEN, "reason": "r"},
    {"unit": GEN, "memory_max": "30M"},
])
def test_malformed_declaration_refuses(entry):
    declared = {**spec(), "release_capped": [entry]}
    with pytest.raises(ValueError):
        memory._declared_classes(declared)


def test_undeclared_unit_is_still_refused(root):
    cgroup(root, "/stray.service")
    services = {APP: service(APP, "/app.service"),
                GEN: service(GEN, state="inactive", load="not-found", maximum="infinity"),
                "stray.service": service("stray.service", "/stray.service")}
    snapshot = memory.reconcile(spec("30M"), services, {}, root)
    findings = budget.admission_findings(spec("30M"), snapshot, 200)
    assert "stray.service: service has no declared memory classification" in findings


def test_declared_check_sums_release_caps_when_the_ram_is_the_boxs(capsys):
    args = argparse.Namespace(quiet=True, emit_check=False, dry_run=False)
    assert budget.check_budget(args, spec("30M"), None, {}, ram_from_box=True) == 0
    assert budget.check_budget(args, spec("60M"), None, {}, ram_from_box=True) == 1
    assert "aggregate MemoryMax 160 MB" in capsys.readouterr().err


def test_installer_renders_no_drop_in_for_release_capped_units(tmp_path):
    declared = yaml.safe_load(BUDGET.read_text())
    assert declared["release_capped"]
    child_vars = dict(os.environ, BUDGET=str(BUDGET), RUNTIME_DROPIN_ROOT=str(tmp_path))
    child_vars.pop("TELEGRAM_BOT_TOKEN", None)
    child_vars.pop("TELEGRAM_CHAT_ID", None)
    out = subprocess.run(
        ["bash", str(INSTALLER), "--dry-run"],
        capture_output=True, text=True, env=child_vars, check=True,
    ).stdout
    rendered = set(re.findall(r"would write /etc/systemd/system/([^/]+)\.d/", out))
    assert rendered == {s["unit"] for s in declared["services"]}
    assert rendered.isdisjoint(e["unit"] for e in declared["release_capped"])


def test_committed_caps_are_the_ruled_gen_caps():
    # Brian's ruling, alpha-engine-config#14905 comment 7463127705, proposal (e);
    # nous-ergon-ops scripts/native_router/prepare_gen_release.py APPROVED_CAPS.
    caps = memory.release_capped_caps(yaml.safe_load(BUDGET.read_text()))
    assert caps == {
        "ne-native-router.service": 768 * MIB,
        "ne-native-proxy.service": 256 * MIB,
        "ne-native-egress-bridge.service": 32 * MIB,
        "nous-ergon-gen.service": 384 * MIB,
        # Not Gen: Praxis's units are live mode. Their caps' one home is the Praxis
        # config, so the budget carries no number for them.
        "praxis.service": None,
        "praxis-deploy.service": None,
        "praxis-beat.service": None,
    }


def test_committed_budget_fits_the_resized_box_with_gen():
    # 7739 MiB is the box's MemTotal and its batch profile's expected_ram_mib
    # (service-memory record, 2026-12-07). Same arithmetic as admission_findings.
    declared = yaml.safe_load(BUDGET.read_text())
    ram = 7739
    ceiling = int(ram * (1 - float(declared["reserve_fraction"]))) * MIB
    limit = int(ceiling * float(declared["max_overcommit_ratio"]))
    # Live-mode rows have no number off-box; on-box admission reserves their loaded caps.
    total = (sum(budget.parse_bytes(s["memory_max"]) for s in declared["services"])
             + sum(cap for cap in memory.release_capped_caps(declared).values() if cap is not None))
    assert total <= limit


# ── Qualification-drill stand-ins (Gen, 2026-12-09 01:20Z) ─────────────────
ROUTER = "ne-native-router.service"
STAND_IN = "ne-qualify-router-1fee3f474aff.service"


def drill_spec():
    return {**spec(), "release_capped": [
        {"unit": ROUTER, "memory_max": "30M", "reason": "pinned release cap", "stand_in": "ne-qualify-router-"}]}


def drill(root, *, production_state="inactive", maximum=str(30 * MIB), name=STAND_IN):
    cgroup(root, f"/{name}")
    services = {APP: service(APP, "/app.service"),
                ROUTER: service(ROUTER, state=production_state, maximum=str(30 * MIB)),
                name: service(name, f"/{name}", maximum=maximum)}
    if production_state != "inactive":
        cgroup(root, f"/{ROUTER}")
        services[ROUTER] = service(ROUTER, f"/{ROUTER}", state=production_state, maximum=str(30 * MIB))
    snapshot = memory.reconcile(drill_spec(), services, {}, root)
    return snapshot, budget.admission_findings(drill_spec(), snapshot, 200)


def test_a_drill_stand_in_is_admitted_at_its_units_cap_while_the_unit_is_stopped(root):
    """The 01:20Z refusal: "ne-qualify-...: service has no declared memory classification"
    mid-drill, so the drill's own sends were refused and Gen's activation with them."""
    snapshot, findings = drill(root)
    assert findings == []
    assert snapshot.rows[STAND_IN].classification == "release-capped"
    assert snapshot.rows[STAND_IN].working_set_bytes == 20 * MIB


def test_a_stand_in_beside_its_running_unit_refuses(root):
    _, findings = drill(root, production_state="active")
    assert f"{STAND_IN}: drill stand-in runs while {ROUTER} is active; one reservation cannot hold both" in findings


def test_a_stand_in_with_another_cap_refuses(root):
    _, findings = drill(root, maximum=str(31 * MIB))
    assert any(f.startswith(f"{STAND_IN}: loaded MemoryMax {31 * MIB} bytes differs") for f in findings)


@pytest.mark.parametrize("name", ["ne-qualify-router-xyz.service", "ne-qualify-router-1fee3f474aff0.service",
                                  "ne-qualify-routerx-1fee3f474aff.service"])
def test_only_the_declared_stand_in_shape_is_classified(root, name):
    _, findings = drill(root, name=name)
    assert f"{name}: service has no declared memory classification" in findings


def test_stand_ins_do_not_change_the_t1_1_aggregate():
    assert memory.release_capped_caps(drill_spec()) == {ROUTER: 30 * MIB}


@pytest.mark.parametrize("prefix", ["", "ne-qualify-router", "ne/qualify-", 7])
def test_malformed_stand_in_prefix_refuses(prefix):
    declared = {**drill_spec(), "release_capped": [{**drill_spec()["release_capped"][0], "stand_in": prefix}]}
    with pytest.raises(ValueError):
        memory._declared_classes(declared)


def test_committed_gen_units_declare_their_drill_stand_ins():
    # nous-ergon-ops scripts/native_router/qualification_drill.py: f"ne-qualify-{SHORT[unit]}-{run_id[:12]}.service"
    declared = yaml.safe_load(BUDGET.read_text())
    assert {owner: pattern.pattern for pattern, owner in memory.release_stand_ins(declared)} == {
        "ne-native-router.service": r"ne\-qualify\-router\-[0-9a-f]{12}\.service",
        "ne-native-proxy.service": r"ne\-qualify\-proxy\-[0-9a-f]{12}\.service",
        "ne-native-egress-bridge.service": r"ne\-qualify\-bridge\-[0-9a-f]{12}\.service",
        "nous-ergon-gen.service": r"ne\-qualify\-gen\-[0-9a-f]{12}\.service",
    }


# ── Live mode: the cap's one home is the unit's own config (Praxis) ─────────
WORKER = "worker.service"
OWNER = "release config deploy.caps"


def live_spec(*rows):
    return {**spec("30M"), "release_capped": [
        {"unit": WORKER, "owner": OWNER, "reason": "cap set by its unit file"}, *rows]}


def live_worker(root, maximum=str(60 * MIB), *, high=str(10 * MIB), reload="no", state="active"):
    group = ""
    if state == "active":
        cgroup(root, "/worker.service")
        group = "/worker.service"
    return replace(service(WORKER, group, state=state, maximum=maximum),
                   memory_high=high, need_daemon_reload=reload)


def admit_live(root, declared_spec, worker):
    services = {APP: service(APP, "/app.service"), WORKER: worker}
    snapshot = memory.reconcile(declared_spec, services, {}, root)
    return snapshot, budget.admission_findings(declared_spec, snapshot, 200)


def test_t1_1_includes_the_live_worker_cap(root):
    """The budget carries no number for a live row, so the T1-1 sum must take the
    loaded MemoryMax; summing nothing would admit a worker that does not fit."""
    snapshot, findings = admit_live(root, live_spec(), live_worker(root, str(20 * MIB)))
    assert findings == [] and snapshot.live_release_caps == {WORKER: 20 * MIB}
    # 100M service + 30M Gen + 20M worker = 150 MiB > 136 MiB
    _, findings = admit_live(root, {**live_spec(), "release_capped": live_spec()["release_capped"][:1]},
                             live_worker(root, str(40 * MIB)))
    assert findings == ["aggregated application, release-capped and retained resume caps exceed 136 MiB (T1-1)"]


def test_live_memory_high_missing_refuses(root):
    """A unit file that sets MemoryMax but no MemoryHigh has no reclaim window."""
    snapshot, findings = admit_live(root, live_spec(), live_worker(root, high="infinity"))
    expected = f"{WORKER}: loaded MemoryHigh is infinity; its unit file must set a finite cap"
    assert expected in findings and expected in snapshot.findings
    _, findings = admit_live(root, live_spec(), live_worker(root, high=""))
    assert f"{WORKER}: loaded MemoryHigh is missing; its unit file must set a finite cap" in findings


@pytest.mark.parametrize("maximum,shown", [("infinity", "infinity"), ("", "missing"), ("2G", "unparsable"),
                                           ("0", "unparsable")])
def test_live_memory_max_unknown_refuses_without_echoing_the_value(root, maximum, shown):
    _, findings = admit_live(root, live_spec(), live_worker(root, maximum))
    assert f"{WORKER}: loaded MemoryMax is {shown}; its unit file must set a finite cap" in findings
    assert not any(maximum and maximum != "infinity" and maximum in f for f in findings)


@pytest.mark.parametrize("reload,shown", [("yes", "yes"), ("", "missing"), ("maybe", "unparsable")])
def test_need_daemon_reload_refuses_a_live_cap(root, reload, shown):
    """Between a release's link swap and its daemon-reload the loaded cap is not
    the unit file's; reserving it would reserve a stale number."""
    snapshot, findings = admit_live(root, live_spec(), live_worker(root, reload=reload))
    assert f"{WORKER}: NeedDaemonReload is {shown}, so the loaded caps may not be its unit file's" in findings
    assert WORKER not in snapshot.live_release_caps


@pytest.mark.parametrize("load", ["not-found", "masked", "error"])
def test_live_unit_systemd_cannot_load_refuses(root, load):
    """No declared number to fall back on: an unloaded live unit reserves nothing, so it refuses."""
    _, findings = admit_live(root, live_spec(), replace(live_worker(root, state="inactive"), load=load))
    assert any(f.startswith(f"{WORKER}: LoadState {load}, so the MemoryMax") for f in findings)


@pytest.mark.parametrize("extra", [{"memory_max": "2G"}, {"memory_max": "infinity"}])
def test_live_mode_row_with_numbers_refused(extra):
    """Two homes for one cap: the number here would drift from the owner's."""
    declared = live_spec()
    declared["release_capped"][0].update(extra)
    with pytest.raises(ValueError, match="live-mode"):
        memory._declared_classes(declared)


def test_live_row_with_stand_in_refused():
    """reconcile() admits a stand-in at its unit's declared cap; a live row has none."""
    declared = live_spec()
    declared["release_capped"][0]["stand_in"] = "worker-qualify-"
    with pytest.raises(ValueError, match="live-mode"):
        memory._declared_classes(declared)
    with pytest.raises(ValueError, match="live-mode"):
        memory.release_stand_ins(declared)


@pytest.mark.parametrize("row", [
    {"unit": WORKER, "owner": OWNER, "reason": "r", "oneshot": "yes"},
    {"unit": WORKER, "owner": "", "reason": "r"},
    {"unit": WORKER, "memory_max": "30M", "reason": "r", "oneshot": True},
    {"unit": WORKER, "owner": OWNER, "reason": "r", "memory_high": "1G"},
])
def test_malformed_live_declaration_refuses(row):
    with pytest.raises(ValueError):
        memory._declared_classes({**spec(), "release_capped": [row]})


def test_installed_check_sums_the_live_worker_cap_and_breaches_on_unknown(root, monkeypatch, capsys):
    args = argparse.Namespace(quiet=True, emit_check=False, dry_run=False, meminfo=None)
    monkeypatch.setattr(budget, "live_ram_mb", lambda _meminfo: 200)
    monkeypatch.setattr(budget, "systemd_show", lambda _unit, prop: str(100 * MIB))
    monkeypatch.setattr(budget, "update_peak_marks", lambda *a: None)
    monkeypatch.setattr(budget, "orphan_dropins", lambda *a: [])
    monkeypatch.setattr(budget, "steady_state_mb", lambda *a: (0, [], []))
    monkeypatch.setattr(budget, "approaching_the_cap", lambda *a: None)
    monkeypatch.setattr(budget, "over_provisioned", lambda *a: None)
    monkeypatch.setattr(budget, "unit_uptime_days", lambda *a: 0)
    monkeypatch.setattr(budget, "swap_total_mb", lambda *a: 0)
    declared = {**live_spec(), "release_capped": live_spec()["release_capped"][:1]}
    snapshot, _ = admit_live(root, declared, live_worker(root, str(40 * MIB)))
    assert budget.check_budget(args, declared, snapshot, {}) == 1
    err = capsys.readouterr().err
    assert "BREACH: aggregate MemoryMax 140 MB" in err  # 100M service + 40M live worker > 136M
    # Stopped, so it holds no memory and is no population finding: still a breach.
    shutil.rmtree(root / "worker.service")
    snapshot, _ = admit_live(root, declared, live_worker(root, "infinity", state="inactive"))
    assert snapshot.findings == []
    assert budget.check_budget(args, declared, snapshot, {}) == 1
    err = capsys.readouterr().err
    assert f"BREACH: release cap unknown: {WORKER}: loaded MemoryMax is infinity" in err
    assert "release-cap-unknown" in err


def test_live_memory_high_above_memory_max_refuses(root):
    """MemoryHigh above MemoryMax never throttles: the unit hits the hard cap with no reclaim window."""
    _, findings = admit_live(root, live_spec(), live_worker(root, str(40 * MIB), high=str(50 * MIB)))
    assert (f"{WORKER}: loaded MemoryHigh is above MemoryMax, so it gives no reclaim window "
            "before the hard cap") in findings


def test_paused_live_unit_reserves_its_live_cap(root):
    """A paused live unit skipped the release-capped check, read as unknown and
    refused every deploy; resuming it must still fit, so its loaded cap is reserved."""
    from infrastructure.workload_pauses import WorkloadPause
    pauses = {WORKER: WorkloadPause(None, "test-approval", "paused")}
    declared = {**live_spec(), "release_capped": live_spec()["release_capped"][:1]}
    services = {APP: service(APP, "/app.service"), WORKER: live_worker(root, str(20 * MIB), state="inactive")}
    snapshot = memory.reconcile(declared, services, pauses, root)
    assert snapshot.rows[WORKER].state == "declared-off"
    assert snapshot.live_release_caps == {WORKER: 20 * MIB}
    assert budget.admission_findings(declared, snapshot, 200) == []
    services[WORKER] = live_worker(root, str(40 * MIB), state="inactive")  # 100 + 40 > 136
    snapshot = memory.reconcile(declared, services, pauses, root)
    assert budget.admission_findings(declared, snapshot, 200) == [
        "aggregated application, release-capped and retained resume caps exceed 136 MiB (T1-1)"]
    services[WORKER] = live_worker(root, "infinity", state="inactive")
    snapshot = memory.reconcile(declared, services, pauses, root)
    assert (f"{WORKER}: loaded MemoryMax is infinity; its unit file must set a finite cap"
            in budget.admission_findings(declared, snapshot, 200))


def test_sample_runs_t1_1_with_the_live_worker_cap(root, tmp_path):
    """--sample had no T1-1 sum, so a raised but finite live worker cap left no sample finding."""
    meminfo = tmp_path / "meminfo"
    meminfo.write_text(f"MemTotal: {200 * 1024} kB\n")
    declared = {**live_spec(), "release_capped": live_spec()["release_capped"][:1]}
    snapshot, _ = admit_live(root, declared, live_worker(root, str(20 * MIB)))
    assert not any("T1-1" in f for f in budget.memory_sample(declared, snapshot, meminfo)["admission_findings"])
    shutil.rmtree(root / "worker.service")
    snapshot, _ = admit_live(root, declared, live_worker(root, str(40 * MIB)))
    assert ("aggregated application, release-capped and retained resume caps exceed 136 MiB (T1-1)"
            in budget.memory_sample(declared, snapshot, meminfo)["admission_findings"])
