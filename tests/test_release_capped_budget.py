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
import re
import subprocess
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


def test_installer_renders_no_drop_in_over_a_release_owned_cap(tmp_path):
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
    assert rendered == {s["unit"] for s in declared["services"]} | memory.rendered_units(declared)
    assert rendered.isdisjoint(e["unit"] for e in declared["release_capped"] if not e.get("render"))


def test_committed_caps_are_the_ruled_gen_caps():
    # Brian's ruling, alpha-engine-config#14905 comment 7463127705, proposal (e);
    # nous-ergon-ops scripts/native_router/prepare_gen_release.py APPROVED_CAPS.
    caps = memory.release_capped_caps(yaml.safe_load(BUDGET.read_text()))
    assert caps == {
        "ne-native-router.service": 768 * MIB,
        "ne-native-proxy.service": 256 * MIB,
        "ne-native-egress-bridge.service": 32 * MIB,
        "nous-ergon-gen.service": 384 * MIB,
        # Not Gen: Praxis's always-on worker, at the 2G MemoryMax its rendered unit sets.
        "praxis.service": 2048 * MIB,
    }


def test_committed_budget_fits_the_resized_box_with_gen():
    # 7739 MiB is the box's MemTotal and its batch profile's expected_ram_mib
    # (service-memory record, 2026-12-07). Same arithmetic as admission_findings.
    declared = yaml.safe_load(BUDGET.read_text())
    ram = 7739
    ceiling = int(ram * (1 - float(declared["reserve_fraction"]))) * MIB
    limit = int(ceiling * float(declared["max_overcommit_ratio"]))
    total = (sum(budget.parse_bytes(s["memory_max"]) for s in declared["services"])
             + sum(memory.release_capped_caps(declared).values()))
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


def test_rendered_release_cap_is_judged_at_its_candidate_only_in_preflight(root):
    """praxis.service loads uncapped once its host config stops setting MemoryMax, until
    install-resource-limits.sh writes the rendered drop-in after its own preflight. The
    preflight judges the declared cap; every other mode still refuses the live infinity."""
    rendered = spec("30M")
    rendered["release_capped"][0]["render"] = True
    services = {APP: service(APP, "/app.service"), GEN: running_gen(root, "infinity")}
    live = memory.reconcile(rendered, services, {}, root)
    assert any(GEN in f and "infinity" in f for f in live.findings)
    candidate = memory.reconcile(rendered, services, {}, root, candidate=True)
    assert budget.admission_findings(rendered, candidate, 200, candidate=True) == []


def installed_check(tmp_path, monkeypatch, capsys, *, live_high, load_state="loaded"):
    """--installed over a rendered worker row: its drop-in on disk, its loaded caps as given."""
    rendered = spec("30M")
    rendered["release_capped"][0].update(render=True, memory_high="20M")
    dropin = tmp_path / "etc" / f"{GEN}.d" / "99-resource-limits.conf"
    dropin.parent.mkdir(parents=True)
    dropin.write_text("[Service]\nMemoryHigh=20M\nMemoryMax=30M\n")
    live = {APP: {"MemoryMax": "100M", "MemoryHigh": "80M"}, GEN: {"MemoryMax": "30M", "MemoryHigh": live_high}}
    monkeypatch.setattr(budget, "systemd_show", lambda unit, prop: live[unit].get(prop, "0"))
    monkeypatch.setattr(budget, "update_peak_marks", lambda *a: None)
    monkeypatch.setattr(budget, "live_ram_mb", lambda _path: 200)
    monkeypatch.setattr(budget, "_DROPIN_ROOT", tmp_path / "etc")
    monkeypatch.setattr(budget, "_RUNTIME_DROPIN_ROOT", tmp_path / "run")
    monkeypatch.setattr(budget, "_THROTTLE_STATE", tmp_path / "throttle")
    snapshot = memory.Snapshot("t", {GEN: memory.Observation("release-capped", "observed", None, 0, None,
                                                              load_state=load_state)}, {}, [])
    args = argparse.Namespace(quiet=True, emit_check=False, dry_run=False, meminfo=tmp_path / "meminfo")
    budget.check_budget(args, rendered, snapshot, {})
    return capsys.readouterr().err


def test_a_rendered_worker_running_without_its_memory_high_is_a_breach(tmp_path, monkeypatch, capsys):
    """reconcile() compares only the worker's MemoryMax; MemoryHigh comes only from the drop-in."""
    out = installed_check(tmp_path, monkeypatch, capsys, live_high="infinity")
    assert f"{GEN} (release cap): MemoryHigh drift -- budget declares 20M but systemd has infinity" in out


def test_a_rendered_release_drop_in_is_owned_not_orphaned(tmp_path, monkeypatch, capsys):
    out = installed_check(tmp_path, monkeypatch, capsys, live_high="20M")
    assert "ORPHAN" not in out and "drift" not in out


def test_a_rendered_unit_systemd_does_not_find_is_not_drift(tmp_path, monkeypatch, capsys):
    """A first install, or a release restore that unlinked the unit, leaves no loaded caps."""
    out = installed_check(tmp_path, monkeypatch, capsys, live_high="infinity", load_state="not-found")
    assert "drift" not in out
