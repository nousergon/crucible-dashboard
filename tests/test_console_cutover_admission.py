"""The nousergon-console host_deploy cutover passes live admission at every step.

WHY (crucible-dashboard#1092 review, 2026-12-22). The console moves from
nousergon-console.service to nousergon-console-serve.service, which
nousergon_lib.host_deploy installs from the console release. The dashboard
deploy runs install-resource-limits.sh, whose live admission runs before it
writes anything. A `services:` row for serve refused the absent unit before the
first host_deploy run ("application has no cgroup and is not verified paused",
and its unknown live cap), so the installer never got past admission. A
`services:` row for the legacy unit refuses the same way once the handoff has
stopped it.

These tests replay both sides of the cutover through the real reconcile() and
admission_findings(), with the committed budget rows, and run the real
installer over them:
  (a) before the first host_deploy run: legacy running under its installed
      99-resource-limits.conf drop-in, serve not installed;
  (b) after it: serve running with the cap its own unit file carries, legacy
      stopped and disabled, its drop-in still installed.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from dataclasses import asdict, replace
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
SERVE = "nousergon-console-serve.service"
LEGACY = "nousergon-console.service"
DROP_IN = "99-resource-limits.conf"
#: The caps the console's release unit file carries (nousergon-console console/host_units.py).
SERVE_HIGH, SERVE_MAX = 670 * MIB, 950 * MIB
RAM_MB = 4096


def committed_rows() -> list[dict[str, object]]:
    rows = yaml.safe_load(BUDGET.read_text())["release_capped"]
    return [row for row in rows if row["unit"] in (SERVE, LEGACY)]


def spec(*, services=(), release_capped=None) -> dict[str, object]:
    # ram 4096 MiB, reserve 0.15, ratio 1.0 -> T1-1 limit 3481 MiB: 100 + 950 + 950 fits.
    return {
        "ram_mb": RAM_MB, "reserve_fraction": 0.15, "max_overcommit_ratio": 1.0,
        "max_steady_state_fraction": 0.5,
        "services": [{"unit": APP, "port": 9000, "memory_high": "80M", "memory_max": "100M"}, *services],
        "release_capped": committed_rows() if release_capped is None else release_capped,
    }


#: The legacy unit's `services:` row before the move, as the installer rendered it.
LEGACY_SERVICE_ROW = {"unit": LEGACY, "port": 5180, "memory_high": "670M", "memory_max": "950M"}
#: The rejected design: serve as an application row.
SERVE_SERVICE_ROW = {"unit": SERVE, "port": 5180, "memory_high": "670M", "memory_max": "950M"}


def cgroup(root: Path, group: str, *, high: int | None = None, maximum: int | None = None) -> None:
    directory = root / group.lstrip("/")
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "cgroup.procs").write_text("" if group in ("/", "/system.slice") else "142")
    (directory / "cgroup.events").write_text("populated 1\n")
    (directory / "memory.stat").write_text(f"anon {16 * MIB}\nfile 0\n")
    (directory / "memory.swap.current").write_text("0")
    if maximum is not None:
        (directory / "memory.max").write_text(f"{maximum}\n")
        (directory / "memory.high").write_text(f"{high}\n")


def unit(name, *, load="loaded", active="active", group="", enablement="enabled", maximum="infinity",
         high="infinity", fragment="", drop_ins="") -> memory.Service:
    running = active == "active"
    return memory.Service(
        name, frozenset({name}), load, active, "simple", group, enablement, str(maximum), 142 if running else 0,
        substate="running" if running else "dead", fragment=fragment, memory_high=str(high),
        need_daemon_reload="no" if load == "loaded" else "", drop_in_paths=drop_ins)


@pytest.fixture
def box(tmp_path: Path):
    """A cgroup root, a unit directory and the legacy unit as it is installed today."""
    root, units = tmp_path / "cgroup", tmp_path / "units"
    cgroup(root, "/")
    cgroup(root, "/system.slice")
    cgroup(root, "/app.service")
    units.mkdir()
    (units / LEGACY).write_text(
        "[Service]\nExecStart=/bin/true\nMemoryHigh=300M\nMemoryMax=400M\nOOMPolicy=stop\n")
    (units / f"{LEGACY}.d").mkdir()
    # The installer's render of the legacy unit's former `services:` row.
    (units / f"{LEGACY}.d" / DROP_IN).write_text(
        "[Unit]\nStartLimitIntervalSec=300\n\n[Service]\nMemoryAccounting=yes\nMemoryHigh=670M\n"
        "MemoryMax=950M\nRestart=always\n")
    return root, units


def before_bootstrap(root: Path, units: Path) -> dict[str, memory.Service]:
    cgroup(root, "/system.slice/nousergon-console.service", high=SERVE_HIGH, maximum=SERVE_MAX)
    return {
        APP: unit(APP, group="/app.service", maximum=100 * MIB, high=80 * MIB),
        LEGACY: unit(LEGACY, group="/system.slice/nousergon-console.service", maximum=SERVE_MAX,
                     high=SERVE_HIGH, fragment=str(units / LEGACY),
                     drop_ins=str(units / f"{LEGACY}.d" / DROP_IN)),
        SERVE: unit(SERVE, load="not-found", active="inactive", enablement=""),
    }


def after_bootstrap(root: Path, units: Path, *, serve_max: int | str = SERVE_MAX) -> dict[str, memory.Service]:
    (units / SERVE).write_text(f"[Service]\nExecStart=/bin/true\nMemoryHigh=670M\nMemoryMax={serve_max}\n")
    cgroup(root, "/system.slice/nousergon-console-serve.service", high=SERVE_HIGH, maximum=serve_max)
    services = before_bootstrap(root, units)
    shutil.rmtree(root / "system.slice" / LEGACY)  # stopped: systemd removed its cgroup
    services[LEGACY] = replace(services[LEGACY], active="inactive", substate="dead", group="",
                               enablement="disabled", main_pid=0)
    services[SERVE] = unit(SERVE, group="/system.slice/nousergon-console-serve.service", maximum=serve_max,
                           high=SERVE_HIGH, fragment=str(units / SERVE))
    return services


def admit(root: Path, declared: dict[str, object], services: dict[str, memory.Service]):
    snapshot = memory.reconcile(declared, services, {}, root)
    return snapshot, budget.admission_findings(declared, snapshot, RAM_MB)


@pytest.mark.parametrize("state", [before_bootstrap, after_bootstrap])
def test_both_sides_of_the_cutover_are_admitted_with_both_caps_reserved(box, state):
    root, units = box
    snapshot, findings = admit(root, spec(), state(root, units))
    assert snapshot.findings == [] and findings == []
    assert {snapshot.rows[name].classification for name in (SERVE, LEGACY)} == {"release-capped"}
    assert budget.release_reservation(spec(), snapshot).steady == {SERVE: SERVE_MAX, LEGACY: SERVE_MAX}


def test_a_serve_unit_without_its_own_cap_is_refused_by_name(box):
    """A release whose unit file carries no cap (the drop-in it used to rely on is
    never rendered for it) must not start uncapped and read as admitted."""
    root, units = box
    _, findings = admit(root, spec(), after_bootstrap(root, units, serve_max="infinity"))
    assert f"release cap unknown: {SERVE}: loaded MemoryMax: infinity" in findings


def test_the_services_rows_this_replaces_refuse_the_cutover(box):
    """Why neither unit is a `services:` row: each refuses one side of the cutover."""
    root, units = box
    serve_row = spec(services=[LEGACY_SERVICE_ROW, SERVE_SERVICE_ROW], release_capped=[])
    _, findings = admit(root, serve_row, before_bootstrap(root, units))
    assert f"{SERVE}: application has no cgroup and is not verified paused" in findings
    legacy_row = spec(services=[LEGACY_SERVICE_ROW], release_capped=[r for r in committed_rows() if r["unit"] == SERVE])
    _, findings = admit(root, legacy_row, after_bootstrap(root, units))
    assert f"{LEGACY}: application has no cgroup and is not verified paused" in findings


def test_the_legacy_drop_in_is_owned_once_its_row_moves(box, monkeypatch):
    root, units = box
    monkeypatch.setattr(budget, "_DROPIN_ROOT", units)
    assert budget.orphan_dropins({APP}) != []  # the check this ownership answers
    owned = {APP} | {row["unit"] for row in committed_rows()}
    assert budget.orphan_dropins(owned) == []


# ── The real installer over both states ──────────────────────────────────────
# A checker that is the real check_memory_budget.main(), with systemd's inventory
# replaced by the fixture state and the RAM by the budget's own figure.
CHECKER = """\
import json, pathlib, sys
sys.path.insert(0, {repo!r})
from infrastructure import check_memory_budget as budget
from infrastructure import systemd_memory as memory
state = json.loads(pathlib.Path({state!r}).read_text())
services = {{name: memory.Service(**{{**fields, "names": frozenset(fields["names"]),
                                      "triggered_by": frozenset(fields["triggered_by"])}})
            for name, fields in state.items()}}
budget.capture = lambda spec, pauses, root, **kw: memory.reconcile(spec, services, pauses, root)
budget.load_workload_pauses = lambda: {{}}
sys.argv += ["--cgroup-root", {root!r}, "--meminfo", {meminfo!r}, "--batch-profile", {profile!r}]
sys.exit(budget.main())
"""


def installer(tmp_path: Path, root: Path, units: Path):
    infra = tmp_path / "infra"
    infra.mkdir()
    (infra / "install-resource-limits.sh").write_text(INSTALLER.read_text())
    (infra / "generate-box-manifest.py").write_text("")
    state = tmp_path / "state.json"
    meminfo = tmp_path / "meminfo"
    meminfo.write_text(f"MemTotal: {RAM_MB * 1024} kB\n")
    (infra / "check_memory_budget.py").write_text(CHECKER.format(
        repo=str(REPO_ROOT), state=str(state), root=str(root), meminfo=str(meminfo),
        profile=str(tmp_path / "no-batch-profile.json")))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "systemctl").write_text("#!/bin/sh\nexit 0\n")
    (bin_dir / "systemctl").chmod(0o755)
    budget_file = tmp_path / "budget.yaml"
    env = {**os.environ, "BUDGET": str(budget_file), "DROPIN_ROOT": str(units),
           "RUNTIME_DROPIN_ROOT": str(tmp_path / "run"), "RESOURCE_LIMITS_RECORD": str(tmp_path / "record"),
           "PATH": f"{bin_dir}:{os.environ['PATH']}"}

    def run(declared: dict[str, object], services: dict[str, memory.Service]) -> subprocess.CompletedProcess[str]:
        budget_file.write_text(yaml.safe_dump(declared))
        state.write_text(json.dumps({name: {**asdict(s), "names": sorted(s.names),
                                            "triggered_by": sorted(s.triggered_by)}
                                     for name, s in services.items()}))
        return subprocess.run(["bash", str(infra / "install-resource-limits.sh")],
                              capture_output=True, text=True, env=env)
    return run


def test_the_installer_completes_on_both_sides_and_keeps_the_legacy_cap(box, tmp_path):
    root, units = box
    run = installer(tmp_path, root, units)
    legacy_cap = (units / f"{LEGACY}.d" / DROP_IN).read_text()
    for state in (before_bootstrap, after_bootstrap):
        done = run(spec(), state(root, units))
        assert done.returncode == 0, done.stderr
        assert "memory admission refused" not in done.stderr
        # Never rendered for a release-capped unit: legacy keeps its cap, serve brings its own.
        assert (units / f"{LEGACY}.d" / DROP_IN).read_text() == legacy_cap
        assert not (units / f"{SERVE}.d").exists()
        assert (units / f"{APP}.d" / DROP_IN).is_file()


def test_the_installer_refused_the_serve_services_row_before_writing(box, tmp_path):
    """The #1092 deadlock, replayed: admission refuses before any drop-in is written."""
    root, units = box
    run = installer(tmp_path, root, units)
    done = run(spec(services=[LEGACY_SERVICE_ROW, SERVE_SERVICE_ROW], release_capped=[]),
               before_bootstrap(root, units))
    assert done.returncode == 1
    assert f"memory admission refused: {SERVE}: application has no cgroup" in done.stderr
    assert not (units / f"{SERVE}.d").exists() and not (units / f"{APP}.d").exists()
