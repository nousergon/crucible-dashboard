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
import json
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
    expected = f"release cap unknown: {GEN}: loaded MemoryMax vs declared: mismatch"
    assert expected in findings
    # A cap fault is admission's, never a population finding: one alert identity, running or not.
    assert expected not in snapshot.findings
    assert str(31 * MIB) not in str(snapshot.rows[GEN])


@pytest.mark.parametrize("maximum", ["", "infinity"])
def test_missing_or_unbounded_memory_max_refuses(root, maximum):
    _, findings = admit(root, spec("30M"), running_gen(root, maximum))
    kind = "infinity" if maximum else "missing"
    assert f"release cap unknown: {GEN}: loaded MemoryMax: {kind}" in findings


def test_installed_but_stopped_unit_with_a_wrong_cap_refuses(root):
    stopped = service(GEN, state="inactive", maximum="infinity")
    snapshot, findings = admit(root, spec("30M"), stopped)
    assert f"release cap unknown: {GEN}: loaded MemoryMax: infinity" in findings
    assert snapshot.findings == []  # holds no memory; refused for admission only


def test_unknown_release_unit_refuses(root):
    _, findings = admit(root, spec("30M"), None)
    assert f"{GEN}: no systemd inventory entry" in findings
    _, findings = admit(root, spec("30M"), service(GEN, state="inactive", load="error"))
    assert f"release cap unknown: {GEN}: LoadState: not_loaded" in findings


def test_running_without_a_unit_file_refuses(root):
    cgroup(root, "/gen.service")
    orphan = service(GEN, "/gen.service", load="not-found", maximum="infinity")
    _, findings = admit(root, spec("30M"), orphan)
    assert f"release cap unknown: {GEN}: running without a unit file: not_loaded" in findings


def test_release_capped_units_are_always_queried(root):
    expected = {unit for unit, (category, _) in memory._declared_classes(spec()).items()
                if category in memory._MANDATORY_CLASSES}
    assert GEN in expected


@pytest.mark.parametrize("entry", [
    {"unit": GEN, "memory_max": "infinity", "reason": "r"},
    {"unit": GEN, "reason": "r"},
    {"unit": GEN, "memory_max": "30M"},
    # box_health probes the port: one it cannot use would leave the unit unprobed.
    *({"unit": GEN, "memory_max": "30M", "reason": "r", "port": port} for port in ("5180", 0, 65536, True)),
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
    assert any(f.startswith("stray.service: service has no declared memory classification") for f in findings)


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
        # Not Gen: the console's host_deploy cutover (tests/test_console_cutover_admission.py).
        # Declared mode, so the not-yet-installed serve unit reserves its cap.
        "nousergon-console-serve.service": 950 * MIB,
        "nousergon-console.service": 950 * MIB,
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
    assert f"release cap unknown: {STAND_IN}: production unit running: overlap" in findings


def test_a_stand_in_with_another_cap_refuses(root):
    _, findings = drill(root, maximum=str(31 * MIB))
    assert f"release cap unknown: {STAND_IN}: loaded MemoryMax vs declared: mismatch" in findings


@pytest.mark.parametrize("name", ["ne-qualify-router-xyz.service", "ne-qualify-router-1fee3f474aff0.service",
                                  "ne-qualify-routerx-1fee3f474aff.service"])
def test_only_the_declared_stand_in_shape_is_classified(root, name):
    _, findings = drill(root, name=name)
    assert any(f.startswith(f"{name}: service has no declared memory classification") for f in findings)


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
# Every live test goes through release_cap_verdict(), the one path that admits
# or refuses a release cap, via reconcile() as production does.


WORKER = "worker.service"
OWNER = "release config deploy.caps"


@pytest.fixture(autouse=True)
def no_retry_wait(monkeypatch):
    monkeypatch.setattr(memory, "MISMATCH_RETRY_S", 0)


@pytest.fixture
def units(tmp_path_factory):
    return tmp_path_factory.mktemp("units")


def live_spec(*rows):
    return {**spec("30M"), "release_capped": [
        {"unit": WORKER, "owner": OWNER, "reason": "cap set by its unit file"}, *rows]}


def worker_only():
    return {**live_spec(), "release_capped": live_spec()["release_capped"][:1]}


def unit_file(units, *, high="10M", maximum="60M", body=None, name=WORKER):
    path = units / name
    path.write_text(body if body is not None else
                    f"[Unit]\nDescription=w\n\n[Service]\nExecStart=/bin/true\nMemoryHigh={high}\nMemoryMax={maximum}\n")
    return path


def live_worker(root, units, maximum=60 * MIB, *, high=10 * MIB, reload="no", state="active",
                disk=None, kernel_max=None, drop_ins=""):
    """A worker as systemd reports it. `disk` is the unit file's (high, max); by
    default it matches the loaded values, as after a successful daemon-reload."""
    fragment = unit_file(units, high=(disk or (str(high), str(maximum)))[0],
                         maximum=(disk or (str(high), str(maximum)))[1])
    group = ""
    if state == "active":
        directory = cgroup(root, "/worker.service")
        (directory / "memory.max").write_text(f"{kernel_max if kernel_max is not None else maximum}\n")
        (directory / "memory.high").write_text(f"{high}\n")
        group = "/worker.service"
    return replace(service(WORKER, group, state=state, maximum=str(maximum) if isinstance(maximum, int) else maximum),
                   memory_high=str(high) if isinstance(high, int) else high, need_daemon_reload=reload,
                   fragment=str(fragment), drop_in_paths=drop_ins)


def admit_live(root, declared_spec, worker):
    services = {APP: service(APP, "/app.service"), WORKER: worker}
    snapshot = memory.reconcile(declared_spec, services, {}, root)
    return snapshot, budget.admission_findings(declared_spec, snapshot, 200)


def refused(kind, where):
    return f"release cap unknown: {WORKER}: {where}: {kind}"


def test_t1_1_includes_the_live_worker_cap(root, units):
    """The budget carries no number for a live row, so the T1-1 sum must take the
    admitted cap; summing nothing would admit a worker that does not fit."""
    snapshot, findings = admit_live(root, live_spec(), live_worker(root, units, 20 * MIB))
    assert findings == [] and snapshot.release_caps[WORKER].bytes == 20 * MIB
    shutil.rmtree(root / "worker.service")
    _, findings = admit_live(root, worker_only(), live_worker(root, units, 40 * MIB))  # 100 + 40 > 136
    assert findings == ["aggregated application, release-capped and retained resume caps exceed 136 MiB (T1-1)"]


def test_an_installed_service_with_its_own_cap_and_no_row_enters_the_t1_1_sum(root, units, monkeypatch):
    """Without a row, a self-capped service must still be summed: 100 + 40 > 136."""
    monkeypatch.setattr(memory, "_LOCAL_UNITS", (f"{units}/",))
    no_rows = {**spec(), "release_capped": []}
    snapshot, findings = admit_live(root, no_rows, live_worker(root, units, 20 * MIB))
    assert findings == [] and snapshot.release_caps[WORKER].bytes == 20 * MIB
    assert "oneshot" not in snapshot.self_capped[WORKER]
    shutil.rmtree(root / "worker.service")
    _, findings = admit_live(root, no_rows, live_worker(root, units, 40 * MIB, state="inactive"))
    assert findings == ["aggregated application, release-capped and retained resume caps exceed 136 MiB (T1-1)"]


@pytest.mark.parametrize("high,kind", [("infinity", "infinity"), ("", "missing")])
def test_live_memory_high_missing_refuses(root, units, high, kind):
    """A unit file that sets MemoryMax but no MemoryHigh has no reclaim window."""
    _, findings = admit_live(root, live_spec(), live_worker(root, units, high=high, disk=("10M", "60M")))
    assert refused(kind, "loaded MemoryHigh") in findings


@pytest.mark.parametrize("maximum,kind", [("infinity", "infinity"), ("", "missing"), ("2G", "unparsable"),
                                          ("0", "unparsable"), ("1" * 14, "unparsable"), ("1024", "below_page")])
def test_live_memory_max_unknown_refuses_without_echoing_the_value(root, units, maximum, kind):
    snapshot, findings = admit_live(root, live_spec(), live_worker(root, units, maximum, disk=("10M", "60M")))
    assert refused(kind, "loaded MemoryMax") in findings
    if maximum not in ("", "infinity", "0"):
        assert not any(maximum in f for f in findings) and maximum not in str(snapshot.rows[WORKER])


@pytest.mark.parametrize("reload", ["yes", "", "maybe"])
def test_need_daemon_reload_refuses_a_live_cap(root, units, reload):
    """Between a release's link swap and its daemon-reload the loaded cap is not the unit file's."""
    snapshot, findings = admit_live(root, live_spec(), live_worker(root, units, reload=reload))
    assert refused("unreloaded", "NeedDaemonReload") in findings
    assert snapshot.release_caps[WORKER].bytes is None


@pytest.mark.parametrize("load", ["not-found", "masked", "error"])
def test_live_unit_systemd_cannot_load_refuses(root, units, load):
    """No declared number to fall back on: an unloaded live unit reserves nothing, so it refuses."""
    _, findings = admit_live(root, live_spec(), replace(live_worker(root, units, state="inactive"), load=load))
    assert refused("not_loaded", "LoadState") in findings


def test_live_memory_high_above_memory_max_refuses(root, units):
    """MemoryHigh above MemoryMax never throttles: the unit hits the hard cap with no reclaim window."""
    _, findings = admit_live(root, live_spec(), live_worker(root, units, 40 * MIB, high=50 * MIB))
    assert refused("high_above_max", "loaded MemoryHigh") in findings


def test_stopped_unit_whose_disk_file_differs_from_loaded_is_refused(root, units):
    """A failed reload after a rollback re-pointed the unit at an OLDER file leaves
    NeedDaemonReload=no (systemd flags only a newer mtime): the next start would
    run under a cap nobody reserved."""
    worker = live_worker(root, units, 60 * MIB, state="inactive", disk=("10M", "40M"))
    snapshot, findings = admit_live(root, live_spec(), worker)
    assert refused("mismatch", "loaded MemoryMax vs unit files") in findings
    assert snapshot.release_caps[WORKER].bytes is None


def test_rollback_to_an_older_fragment_with_need_daemon_reload_no_is_refused_while_running(root, units):
    """The real mechanism: FragmentPath is an /etc link through `current`. A rollback
    re-points `current` at the older release, then its daemon-reload fails, so
    systemd still runs the newer caps with NeedDaemonReload=no (the older file's
    mtime is not newer). Reading through the link sees the older file's caps."""
    releases = units / "releases"
    for release, cap in (("new", "20M"), ("old", "15M")):
        (releases / release / "systemd").mkdir(parents=True)
        (releases / release / "systemd" / WORKER).write_text(
            f"[Service]\nExecStart=/bin/true\nMemoryHigh=10M\nMemoryMax={cap}\n")
    current = units / "current"
    current.symlink_to(releases / "new")
    link = units / "etc" / WORKER
    link.parent.mkdir()
    link.symlink_to(current / "systemd" / WORKER)
    worker = replace(live_worker(root, units, 20 * MIB), fragment=str(link))
    snapshot, findings = admit_live(root, worker_only(), worker)
    assert findings == [] and snapshot.release_caps[WORKER].bytes == 20 * MIB
    current.unlink()
    current.symlink_to(releases / "old")  # rollback re-points `current`; the reload then fails
    assert worker.need_daemon_reload == "no"
    _, findings = admit_live(root, worker_only(), worker)
    assert refused("mismatch", "loaded MemoryMax vs unit files") in findings


def test_running_unit_without_kernel_memory_files_is_refused(root, units):
    """A cgroup with the memory controller off enforces no cap at all; only a gone
    cgroup directory means the unit stopped and falls to the stopped rule."""
    worker = live_worker(root, units, 20 * MIB)
    (root / "worker.service" / "memory.high").unlink()
    _, findings = admit_live(root, worker_only(), worker)
    assert refused("missing", "kernel memory.high") in findings


def test_a_later_drop_in_assignment_wins_over_the_fragment(root, units):
    drop_in = units / "50-caps.conf"
    drop_in.write_text("[Service]\nMemoryMax=20M\n")
    worker = live_worker(root, units, 20 * MIB, disk=("10M", "2G"), drop_ins=str(drop_in))
    snapshot, findings = admit_live(root, worker_only(), worker)
    assert findings == [] and snapshot.release_caps[WORKER].bytes == 20 * MIB


@pytest.mark.parametrize("line", ["MemoryMax=10%", "MemoryMax=1.5G", "MemoryMax=%i", "MemoryMax=", "MemoryMax=60m",
                                  "MemoryMax=60M \\"])
def test_unit_file_forms_this_check_does_not_read_are_refused(root, units, line, monkeypatch):
    worker = live_worker(root, units, 60 * MIB, state="inactive")
    unit_file(units, body=f"[Service]\nMemoryHigh=10M\n{line}\n")
    _, findings = admit_live(root, live_spec(), worker)
    assert any(f.startswith(f"release cap unknown: {WORKER}: ") and f.endswith(": unparsable") for f in findings)


def test_caps_outside_the_service_section_do_not_count(root, units):
    worker = live_worker(root, units, 60 * MIB, state="inactive")
    unit_file(units, body="[Unit]\nMemoryMax=60M\n\n[Service]\nMemoryHigh=10M\n")
    _, findings = admit_live(root, live_spec(), worker)
    assert refused("mismatch", "loaded MemoryMax vs unit files") in findings


def test_drop_in_path_with_whitespace_is_refused(root, units):
    worker = live_worker(root, units, 60 * MIB, state="inactive", drop_ins=f"{units}/my caps.conf")
    _, findings = admit_live(root, live_spec(), worker)
    assert refused("unparsable", "DropInPaths") in findings


def test_unreadable_unit_file_is_refused(root, units):
    """A monitor that cannot read the release's unit files must not call the cap known."""
    worker = replace(live_worker(root, units, state="inactive"), fragment=str(units / "absent.service"))
    _, findings = admit_live(root, live_spec(), worker)
    assert refused("unreadable", "unit files") in findings


def test_non_page_aligned_cap_passes(root, units):
    """The kernel stores whole pages; systemd 252 compares page-aligned values, so must we."""
    maximum = 20 * MIB + 1000
    worker = live_worker(root, units, maximum, disk=("10M", str(maximum)),
                         kernel_max=maximum - maximum % memory._PAGE)
    snapshot, findings = admit_live(root, worker_only(), worker)
    assert findings == [] and snapshot.release_caps[WORKER].bytes == maximum


def test_transient_kernel_mismatch_passes_and_persistent_one_refuses(root, units, monkeypatch):
    """systemd may be mid-apply: one re-read after a bounded wait, then refuse."""
    worker = live_worker(root, units, 20 * MIB, kernel_max=10 * MIB)
    snapshot, findings = admit_live(root, worker_only(), worker)
    assert refused("mismatch", "kernel memory.max vs loaded MemoryMax") in findings
    waits = []

    def settle(seconds):
        waits.append(seconds)
        (root / "worker.service" / "memory.max").write_text(f"{20 * MIB}\n")
    monkeypatch.setattr(memory, "MISMATCH_RETRY_S", 2.0)
    monkeypatch.setattr(memory.time, "sleep", settle)
    (root / "worker.service" / "memory.max").write_text(f"{10 * MIB}\n")
    snapshot, findings = admit_live(root, worker_only(), worker)
    assert findings == [] and waits == [2.0]


def test_kernel_infinity_on_a_running_unit_refuses(root, units):
    worker = live_worker(root, units, 60 * MIB, kernel_max="max")
    _, findings = admit_live(root, live_spec(), worker)
    assert refused("infinity", "kernel memory.max") in findings


@pytest.mark.parametrize("extra", [{"memory_max": "2G"}, {"memory_max": "infinity"}])
def test_live_mode_row_with_numbers_refused(extra):
    """Two homes for one cap: the number here would drift from the owner's."""
    declared = live_spec()
    declared["release_capped"][0].update(extra)
    with pytest.raises(ValueError, match="live-mode"):
        memory._declared_classes(declared)


def test_live_row_with_stand_in_refused():
    """A stand-in is admitted at its unit's declared cap; a live row has none."""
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


def installed(monkeypatch):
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
    return args


def test_installed_check_sums_the_live_worker_cap(root, units, monkeypatch, capsys):
    args = installed(monkeypatch)
    snapshot, _ = admit_live(root, worker_only(), live_worker(root, units, 40 * MIB))
    assert budget.check_budget(args, worker_only(), snapshot, {}) == 1
    assert "BREACH: aggregate MemoryMax 140 MB" in capsys.readouterr().err  # 100M service + 40M live worker > 136M


def breach_categories(root, units, monkeypatch, capsys, state):
    shutil.rmtree(root / "worker.service", ignore_errors=True)
    snapshot, _ = admit_live(root, worker_only(), live_worker(root, units, "infinity", state=state,
                                                               disk=("10M", "60M")))
    assert budget.check_budget(installed(monkeypatch), worker_only(), snapshot, {}) == 1
    err = capsys.readouterr().err
    assert f"BREACH: {refused('infinity', 'loaded MemoryMax')}" in err
    return {line for line in err.splitlines() if line.startswith("box-health-categories:")}, err


def test_cap_fault_keeps_one_alert_category_running_or_stopped(root, units, monkeypatch, capsys):
    """box_health confirms an alert by its exact category set. A cap fault that read
    as memory-population-incomplete while a one-shot ran and release-cap-unknown
    after it exited would never confirm."""
    running, err = breach_categories(root, units, monkeypatch, capsys, "active")
    stopped, _ = breach_categories(root, units, monkeypatch, capsys, "inactive")
    assert running == stopped
    assert any("release-cap-unknown" in line for line in running)
    assert "memory-population-incomplete" not in err


def test_paused_live_unit_reserves_its_live_cap(root, units):
    """A paused live unit skipped the cap check, read as unknown and refused every
    deploy; resuming it must still fit, so its cap is judged and reserved."""
    from infrastructure.workload_pauses import WorkloadPause
    pauses = {WORKER: WorkloadPause(None, "test-approval", "paused")}
    for maximum, expected in ((20 * MIB, []),
                              (40 * MIB, ["aggregated application, release-capped and retained resume caps "
                                          "exceed 136 MiB (T1-1)"])):
        services = {APP: service(APP, "/app.service"), WORKER: live_worker(root, units, maximum, state="inactive")}
        snapshot = memory.reconcile(worker_only(), services, pauses, root)
        assert snapshot.rows[WORKER].state == "declared-off"
        assert snapshot.release_caps[WORKER].bytes == maximum
        assert budget.admission_findings(worker_only(), snapshot, 200) == expected
    services[WORKER] = live_worker(root, units, "infinity", state="inactive", disk=("10M", "60M"))
    snapshot = memory.reconcile(worker_only(), services, pauses, root)
    assert refused("infinity", "loaded MemoryMax") in budget.admission_findings(worker_only(), snapshot, 200)


def test_sample_runs_t1_1_with_the_live_worker_cap(root, units, tmp_path):
    """--sample had no T1-1 sum, so a raised but finite live worker cap left no sample finding."""
    meminfo = tmp_path / "meminfo"
    meminfo.write_text(f"MemTotal: {200 * 1024} kB\n")
    snapshot, _ = admit_live(root, worker_only(), live_worker(root, units, 20 * MIB))
    assert not any("T1-1" in f for f in budget.memory_sample(worker_only(), snapshot, meminfo)["admission_findings"])
    shutil.rmtree(root / "worker.service")
    snapshot, _ = admit_live(root, worker_only(), live_worker(root, units, 40 * MIB))
    assert ("aggregated application, release-capped and retained resume caps exceed 136 MiB (T1-1)"
            in budget.memory_sample(worker_only(), snapshot, meminfo)["admission_findings"])


@pytest.mark.parametrize("state", ["active", "inactive"])
def test_sample_record_never_carries_a_rejected_value(root, units, tmp_path, state):
    """The sample record is journaled and uploaded: a refused cap is recorded by kind only."""
    meminfo = tmp_path / "meminfo"
    meminfo.write_text(f"MemTotal: {200 * 1024} kB\n")
    rejected = 77777777  # finite, but not what the unit files say
    snapshot, _ = admit_live(root, worker_only(), live_worker(root, units, rejected, state=state,
                                                              disk=("10M", "60M")))
    record = json.dumps(budget.memory_sample(worker_only(), snapshot, meminfo))
    assert str(rejected) not in record
    assert refused("mismatch", "loaded MemoryMax vs unit files") in record
    assert snapshot.rows[WORKER].cap_kind == "mismatch" and snapshot.rows[WORKER].memory_max is None


# ── The installer admits on every run; --restore renders without admission ───
def installer_box(tmp_path):
    """The real installer beside a checker double, a systemctl double and a tmp drop-in root."""
    infra = tmp_path / "infra"
    infra.mkdir()
    (infra / "install-resource-limits.sh").write_text(INSTALLER.read_text())
    (infra / "check_memory_budget.py").write_text(
        "import os, sys\n"
        "if '--preflight' in sys.argv:\n"
        "    open(os.environ['PREFLIGHT_LOG'], 'a').write('preflight\\n')\n"
        "    sys.exit(int(os.environ['PREFLIGHT_RC']))\n")
    (infra / "generate-box-manifest.py").write_text("")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "systemctl").write_text('#!/bin/sh\nexit "${SYSTEMCTL_RC:-0}"\n')
    (bin_dir / "systemctl").chmod(0o755)
    budget_file = tmp_path / "budget.yaml"
    budget_file.write_text(yaml.safe_dump({"services": [{"unit": APP, "memory_high": "80M", "memory_max": "100M"}]}))
    env = {**os.environ, "BUDGET": str(budget_file), "DROPIN_ROOT": str(tmp_path / "dropins"),
           "RUNTIME_DROPIN_ROOT": str(tmp_path / "run"), "RESOURCE_LIMITS_RECORD": str(tmp_path / "state/record"),
           "PREFLIGHT_LOG": str(tmp_path / "preflight.log"), "PATH": f"{bin_dir}:{os.environ['PATH']}"}

    def run(*args, preflight_rc=0, systemctl_rc=0, sha="unknown"):
        return subprocess.run(["bash", str(infra / "install-resource-limits.sh"), *args], capture_output=True,
                              text=True, env={**env, "PREFLIGHT_RC": str(preflight_rc),
                                              "SYSTEMCTL_RC": str(systemctl_rc), "DEPLOY_SHA": sha})
    return run, budget_file, tmp_path


def test_an_installer_whose_drop_ins_already_match_still_runs_preflight(tmp_path):
    """Release caps are never rendered, so matching drop-ins prove nothing about
    them: the early return before --preflight let a deploy stamp success with no
    live admission."""
    run, _, box = installer_box(tmp_path)
    first = run()
    assert first.returncode == 0, first.stderr
    assert (box / "dropins" / f"{APP}.d" / "99-resource-limits.conf").is_file()
    refused = run(preflight_rc=1)
    assert refused.returncode == 1
    assert "live memory admission failed" in refused.stderr
    assert (box / "preflight.log").read_text().count("preflight") == 2
    assert (box / "state/record").read_text().startswith("# resource-limits admitted ")


def test_restore_renders_without_admission_and_fails_loudly(tmp_path):
    """The revert path must put the reverted tree's drop-ins back even when the
    box fails admission, and must not report success when it could not."""
    run, budget_file, box = installer_box(tmp_path)
    good = budget_file.read_text()
    assert run(sha="good").returncode == 0
    # The failing deploy's own install was admitted before its health check failed.
    budget_file.write_text(yaml.safe_dump({"services": [{"unit": APP, "memory_high": "70M", "memory_max": "90M"}]}))
    assert run(sha="bad").returncode == 0
    budget_file.write_text(good)  # the revert's git reset
    restored = run("--restore", preflight_rc=1, sha="good")
    assert restored.returncode == 0, restored.stderr
    assert "this render was admitted at good" in restored.stdout
    assert (box / "preflight.log").read_text().count("preflight") == 2  # the restore did not admit
    record = (box / "state/record").read_text()
    assert record.startswith("# resource-limits restored good ")
    again = run("--restore", preflight_rc=1, sha="good")  # still known after a restore
    assert "this render was admitted at good" in again.stdout
    record = (box / "state/record").read_text()
    budget_file.write_text(yaml.safe_dump({"services": [{"unit": APP, "memory_high": "60M", "memory_max": "80M"}]}))
    failed = run("--restore", preflight_rc=1, systemctl_rc=1, sha="never")
    assert failed.returncode != 0
    assert "no recorded admission of this render" in failed.stderr
    assert (box / "state/record").read_text() == record  # a failed run records nothing


# ── The re-read is judged afresh, and its bytes are the published cap ────────
def test_sample_publishes_the_cap_the_re_read_admitted(root, units, tmp_path):
    """Praxis links new caps before daemon-reload, so a sample can read the old
    loaded cap, then the new one on the re-read. The verdict reserved 30 MiB
    while the record published the rejected value with cap_kind ok."""
    meminfo = tmp_path / "meminfo"
    meminfo.write_text(f"MemTotal: {200 * 1024} kB\n")
    stale = live_worker(root, units, 22 * MIB, disk=("10M", "30M"), kernel_max=22 * MIB)
    fresh = live_worker(root, units, 30 * MIB)  # reloaded: loaded = disk = kernel
    services = {APP: service(APP, "/app.service"), WORKER: stale}
    snapshot = memory.reconcile(worker_only(), services, {}, root, refresh=lambda _unit: fresh)
    assert snapshot.release_caps[WORKER].bytes == 30 * MIB
    assert (snapshot.rows[WORKER].memory_max, snapshot.rows[WORKER].cap_kind) == (str(30 * MIB), "ok")
    record = json.dumps(budget.memory_sample(worker_only(), snapshot, meminfo))
    assert str(30 * MIB) in record and str(22 * MIB) not in record


def test_a_one_shot_that_starts_during_the_re_read_gets_the_kernel_check(root, units):
    """praxis-beat can start inside the 2 s wait. The re-read kept the first
    `running`, so a now-running unit with memory.max=max was admitted."""
    row = worker_only()["release_capped"][0]
    stopped = live_worker(root, units, 20 * MIB, state="inactive", disk=("10M", "30M"))
    started = live_worker(root, units, 30 * MIB, kernel_max="max")
    verdict = memory.release_cap_verdict(row, stopped, root, running=False, reread=lambda: started)
    assert (verdict.kind, verdict.where, verdict.bytes) == ("infinity", "kernel memory.max", None)


def test_a_running_unit_without_a_control_group_is_refused(root, units):
    row = worker_only()["release_capped"][0]
    verdict = memory.release_cap_verdict(row, replace(live_worker(root, units, 30 * MIB), group=""), root,
                                         running=True)
    assert (verdict.kind, verdict.where) == ("missing", "ControlGroup")


# ── The installer records success only after systemd reloaded the render ─────
@pytest.mark.parametrize("mode,how", [(("--restore",), "restored"), ((), "admitted")])
def test_a_retry_after_a_failed_reload_records_nothing_until_the_reload_succeeds(tmp_path, mode, how):
    """Drop-ins are written before daemon-reload. After a failed reload, a retry
    found them 'already matching', exited 0 and recorded success for limits
    systemd never loaded."""
    run, budget_file, box = installer_box(tmp_path)
    assert run(sha="good").returncode == 0
    record = (box / "state/record").read_text()
    budget_file.write_text(yaml.safe_dump({"services": [{"unit": APP, "memory_high": "70M", "memory_max": "90M"}]}))
    assert run(*mode, systemctl_rc=1, sha="next").returncode != 0
    retry = run(*mode, systemctl_rc=1, sha="next")
    assert retry.returncode != 0
    assert (box / "state/record").read_text() == record
    assert run(*mode, sha="next").returncode == 0
    assert (box / "state/record").read_text().startswith(f"# resource-limits {how} next ")


def test_restore_without_an_admission_record_warns_and_restores(tmp_path):
    """The revert needs a last-good tree, not a record: `sed | tail` on a missing
    record exited 1 with empty stderr after the drop-ins were written."""
    run, _, box = installer_box(tmp_path)
    restored = run("--restore", preflight_rc=1, sha="good")
    assert restored.returncode == 0, restored.stderr
    assert "no readable admission record" in restored.stderr
    assert "no recorded admission of this render" in restored.stderr
    assert (box / "dropins" / f"{APP}.d" / "99-resource-limits.conf").is_file()
    assert (box / "state/record").read_text().startswith("# resource-limits restored good ")
