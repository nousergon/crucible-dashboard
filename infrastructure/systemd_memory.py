"""Reconcile application memory against systemd and the cgroup v2 tree."""

from __future__ import annotations

import functools
import os
import re
import shlex
import shutil
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import TypedDict, cast

if __package__:
    from .batch_memory import MIB, BatchGroup, BatchProfile, probe_name
    from .workload_pauses import WorkloadPause, verify_pause_guard
else:
    from batch_memory import MIB, BatchGroup, BatchProfile, probe_name
    from workload_pauses import WorkloadPause, verify_pause_guard

CGROUP_ROOT = Path("/sys/fs/cgroup")
_UNIT = re.compile(r"[A-Za-z0-9_.@:\\\\-]+\.service", re.ASCII)
_PROPERTIES = (
    "Id", "Names", "LoadState", "ActiveState", "Type", "ControlGroup",
    "UnitFileState", "MemoryMax", "MainPID", "SubState", "FragmentPath", "TriggeredBy", "Slice",
    "MemoryHigh", "NeedDaemonReload", "DropInPaths",
)
_SLICE_LIMITS = (
    ("MemoryHigh", "memory.high"),
    ("MemoryMax", "memory.max"),
    ("MemorySwapMax", "memory.swap.max"),
)
_INACTIVE = {"inactive", "failed"}
_STOPPED_SUBSTATES = {"exited", "dead", "failed"}
# ActiveState values systemd reports while a unit's cgroup is being torn down or
# has just been. The cgroup is already gone, so the unit holds no memory.
_STOPPING_ACTIVE = {"deactivating"}
# SubState values in which a listed unit runs no process. `auto-restart` is a
# Restart= unit waiting out RestartSec (ActiveState=activating): systemd has
# removed its cgroup, so it holds no memory. Measured 2026-12-04 on
# i-09b539c844515d549: box-ci-runner.service (Restart=always, RestartSec=60)
# sat there in 199 of 288 samples, and each read as "activating service has no
# readable ControlGroup", so emit-service-memory exited 2 (incomplete sample).
_NO_PROCESS_SUBSTATES = {"exited", "auto-restart"}


def _consuming(service: Service) -> bool:
    """systemd says the unit has processes (active, not between runs)."""
    return service.active not in _INACTIVE and service.substate not in _NO_PROCESS_SUBSTATES
_LOCAL_UNITS = ("/etc/systemd/system/", "/run/systemd/system/", "/usr/local/lib/systemd/system/")
# Running work is measured load, not a reason to refuse (Brian, 2026-12-02,
# alpha-engine-config-I15079 option A). The box is never quiet: the deploy runs
# in its own scope, an operator may be logged in, and batch jobs start on their
# timers. Their memory is read through the enclosing outer slice like any other
# load and must fit the headroom. Anything outside these declared places still
# refuses as unowned.
_DEPLOY_SCOPE = re.compile(r"/system\.slice/dash-deploy-[0-9a-f]{7,40}\.scope")
_LOGIN_SLICE = re.compile(r"/user\.slice/user-[0-9]+\.slice")
_LOGIN_CHILD = re.compile(r"user@[0-9]+\.service|session-[A-Za-z0-9]+\.scope")
# `release_capped:` declarations and the classes whose units must always be in
# the inventory. A release-capped unit is listed even before its release is
# installed: systemd then answers LoadState=not-found, which is a known absence.
_MANDATORY_CLASSES = {"application", "batch", "release-capped"}
# One size grammar for budget.yaml caps and unit-file caps: a positive decimal
# of at most 13 digits (1 TiB is 13), checked before int(), and systemd's
# parse_size() suffixes (base 1024). Any other form is refused, not guessed.
_SIZE = re.compile(r"([1-9][0-9]{0,12})([KMGT]?)", re.ASCII)
_SIZE_UNITS = {"": 1, "K": 1024, "M": 1024**2, "G": 1024**3, "T": 1024**4}
_SETTLE_ATTEMPTS = 5
_SETTLE_DELAY_S = 0.1


def _load_kind(group: str) -> str | None:
    """Name the declared place of running work a cgroup belongs to, if any."""
    if _DEPLOY_SCOPE.fullmatch(group):
        return "deploy scope counted as measured load"
    if _LOGIN_SLICE.fullmatch(group):
        return "login sessions counted as measured load"
    return None


def _in_login_slice(control_group: str) -> bool:
    parts = control_group.split("/")
    return len(parts) >= 4 and bool(_LOGIN_SLICE.fullmatch("/".join(parts[:3])))


class _BudgetLimits(TypedDict, total=False):
    memory_swap_max: str
    uncensor_until: str | datetime
    cap_proposals: str


class BudgetedUnit(_BudgetLimits):
    unit: str
    memory_high: str
    memory_max: str


class UnitName(TypedDict):
    unit: str


class ClassifiedUnit(UnitName):
    reason: str


class _ReleaseCappedOptions(TypedDict, total=False):
    #: Declared mode: the cap the release unit file must carry, exactly.
    memory_max: str
    #: Unit-name prefix of the release's qualification-drill stand-ins for this unit
    #: (`<prefix><12 hex run id>.service`). See release_stand_ins(). Declared mode only.
    stand_in: str
    #: Live mode: where the cap is set. The row carries no number; the loaded
    #: MemoryMax is read and reserved. See release_cap_bytes().
    owner: str
    #: Live mode: a one-shot, reserved in batch headroom rather than in T1-1.
    oneshot: bool
    #: Either mode: the loopback port box_health probes for this unit, as a
    #: `services:` row's `port` (generate-box-manifest.py).
    port: int


class ReleaseCappedUnit(ClassifiedUnit, _ReleaseCappedOptions):
    """A unit whose MemoryMax a pinned release owns, not install-resource-limits.sh."""


class _ObservationOptions(TypedDict, total=False):
    timer_jobs: list[BudgetedUnit] | None
    headroom_warn_fraction: float | str
    observe_only: list[ClassifiedUnit]
    release_capped: list[ReleaseCappedUnit]
    infrastructure_services: list[ClassifiedUnit]
    timers: list[UnitName]


class ObservationSpec(_ObservationOptions):
    services: list[BudgetedUnit]


class MemoryBudget(ObservationSpec):
    ram_mb: int | str
    reserve_fraction: float | str
    max_overcommit_ratio: float | str
    max_steady_state_fraction: float | str


@dataclass(frozen=True)
class Service:
    unit: str
    names: frozenset[str]
    load: str
    active: str
    kind: str
    group: str
    enablement: str
    memory_max: str
    main_pid: int
    substate: str = ""
    fragment: str = ""
    triggered_by: frozenset[str] = frozenset()
    slice_unit: str = ""
    memory_high: str = ""
    need_daemon_reload: str = ""
    drop_in_paths: str = ""


@dataclass(frozen=True)
class Slice:
    unit: str
    load: str
    active: str
    group: str
    memory_high: str
    memory_max: str
    memory_swap_max: str


@dataclass(frozen=True)
class BatchObservation:
    declared_mib: int
    reserved_mib: int | None
    control_group: str | None
    members: dict[str, str]
    findings: list[str]


@dataclass(frozen=True)
class Observation:
    classification: str
    state: str
    control_group: str | None
    working_set_bytes: int | None
    memory_max: str | None
    reason: str | None = None
    load_state: str | None = None
    #: For a release-capped unit, its CapVerdict kind ("ok" or the refusal
    #: kind). A refused value is never recorded: memory_max is then None.
    cap_kind: str | None = None


@dataclass(frozen=True)
class AdmissionCut:
    started_at: str
    finished_at: str
    working_sets: dict[str, int]
    application_charge_bytes: int | None
    retained_leaf_bytes: int


@dataclass(frozen=True)
class Snapshot:
    timestamp: str
    rows: dict[str, Observation]
    paths: dict[str, Path]
    findings: list[str]
    admission_findings: list[str] = field(default_factory=list)
    aliases: dict[str, str] = field(default_factory=dict)
    batch_profile: BatchProfile | None = None
    batch_profile_error: str | None = None
    batch_groups: dict[str, BatchObservation] = field(default_factory=dict)
    admission_cuts: tuple[AdmissionCut, ...] = ()
    #: release_cap_verdict() for every release-capped unit systemd reported
    #: (declared, live, stand-in and self-capped rows): the only record of their caps.
    release_caps: dict[str, CapVerdict] = field(default_factory=dict)
    #: Live-mode rows reconcile() wrote for in-scope units that have no budget
    #: row but declare a finite cap in their own unit file. See self_capped_row().
    self_capped: dict[str, ReleaseCappedUnit] = field(default_factory=dict)

    def observation(self, name: str) -> Observation | None:
        return self.rows.get(self.aliases.get(name, name))

    @property
    def known_application_bytes(self) -> int:
        return sum(
            row.working_set_bytes for row in self.rows.values()
            if row.classification == "application" and row.working_set_bytes is not None
        )

    @property
    def application_bytes(self) -> int | None:
        return None if self.findings else self.known_application_bytes

    @property
    def highest_admission_cut(self) -> AdmissionCut | None:
        """Largest observed cut total. The samples do not measure intervening peaks."""
        if self.findings or len(self.admission_cuts) != 2:
            return None
        return max(self.admission_cuts, key=lambda cut: sum(cut.working_sets.values()))

    @property
    def admission_working_set_bytes(self) -> int | None:
        cut = self.highest_admission_cut
        return sum(cut.working_sets.values()) if cut is not None else None

    @property
    def batch_reserved_mib(self) -> int | None:
        if self.batch_profile_error or (
            self.batch_profile and len(self.batch_groups) != len(self.batch_profile.groups)
        ):
            return None
        reserves = [row.reserved_mib for row in self.batch_groups.values()]
        return None if None in reserves else sum(value for value in reserves if value is not None)

    @property
    def grouped_units(self) -> set[str]:
        return {unit for row in self.batch_groups.values() if row.reserved_mib is not None
                for unit in row.members}


# Where the host's administration tools live. `ss` (iproute) is in /usr/sbin on
# Amazon Linux, and callers may run this checker with a minimal PATH: the Gen
# qualification and activation preflights pass PATH=/usr/bin:/bin, so a bare
# `ss` was "No such file or directory" and the whole capture was discarded
# (alpha-engine-config-I14905, 2026-12-07). The caller's PATH still wins.
_SYSTEM_PATH = "/usr/sbin:/usr/bin:/sbin:/bin"


def _resolve(tool: str) -> str:
    found = shutil.which(tool) or shutil.which(tool, path=_SYSTEM_PATH)
    if found is None:
        raise RuntimeError(f"{tool} is not installed (searched PATH and {_SYSTEM_PATH})")
    return found


def _command(*args: str) -> str:
    result = subprocess.run(
        (_resolve(args[0]), *args[1:]), text=True, capture_output=True, timeout=15, check=False,
        env={**os.environ, "LC_ALL": "C"},
    )
    if result.returncode:
        raise RuntimeError(f"{args[0]} {args[1]} failed: {result.stderr.strip()}")
    return result.stdout


def _valid_unit(unit: str) -> bool:
    return bool(_UNIT.fullmatch(unit)) and not unit.startswith("-")


def service_names(value: str) -> frozenset[str]:
    """Decode systemctl's quoted Names array while preserving unit-name escapes."""
    names = frozenset(shlex.split(value))
    if any(not _valid_unit(name) for name in names):
        raise ValueError("systemd returned invalid service aliases")
    return names


def live_services(expected: set[str]) -> dict[str, Service]:
    """Resolve live and declared names, including aliases and inactive entries."""
    return _live_services(expected, None)[0]


def _service_listing(stdout: str) -> set[str]:
    listed = {line.split()[0] for line in stdout.splitlines() if line.strip()}
    if any(not _valid_unit(unit) for unit in listed):
        raise ValueError("systemd service inventory contains invalid names")
    return listed


def _show_properties(names: set[str], properties: tuple[str, ...]) -> list[dict[str, str]]:
    shown = _command(
        "systemctl", "show", "--all", "--no-pager",
        *(f"--property={key}" for key in properties), "--", *sorted(names),
    )
    return [dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
            for block in shown.strip().split("\n\n")]


def _batch_service_files(profile: BatchProfile) -> set[str]:
    installed = _service_listing(_command(
        "systemctl", "list-unit-files", "--type=service", "--no-legend", "--no-pager",
    ))
    locations = shlex.split(_command("systemctl", "show", "--property=UnitPath", "--value"))
    if not locations or not all(Path(location).is_absolute() for location in locations):
        raise ValueError("systemd UnitPath is empty or invalid")
    for directory in map(Path, locations):
        try:
            entries = list(directory.iterdir())
        except FileNotFoundError:
            continue  # Systemd includes optional search directories in UnitPath.
        # list-unit-files omits instances which exist only as a drop-in. They
        # can override the template even when no timer has loaded them yet.
        installed.update(entry.name.removesuffix(".d") for entry in entries
                         if entry.name.endswith(".service.d") and entry.is_dir())
    return {unit for unit in installed if not unit.endswith("@.service")
            and any(group.member_for(unit) is not None for group in profile.groups)}


def _service(values: dict[str, str]) -> Service:
    unit = values.get("Id", "")
    if not _valid_unit(unit) or not values.get("LoadState") or not values.get("ActiveState"):
        raise ValueError("systemd service inventory contains an incomplete entry")
    try:
        aliases = service_names(values.get("Names", "")) | {unit}
    except ValueError as error:
        raise ValueError(f"{unit}: invalid Names returned by systemd: {error}") from error
    raw_pid = values.get("MainPID", "") or "0"
    if not raw_pid.isdecimal():
        raise ValueError(f"{unit}: invalid MainPID returned by systemd")
    return Service(
        unit, aliases, values["LoadState"], values["ActiveState"],
        values.get("Type", ""), values.get("ControlGroup", ""),
        values.get("UnitFileState", ""), values.get("MemoryMax", ""),
        int(raw_pid), values.get("SubState", ""), values.get("FragmentPath", ""),
        frozenset(values.get("TriggeredBy", "").split()), values.get("Slice", ""),
        values.get("MemoryHigh", ""), values.get("NeedDaemonReload", ""), values.get("DropInPaths", ""),
    )


def reread_service(unit: str) -> Service | None:
    """systemd's current view of one unit, for release_cap_verdict()'s one re-read."""
    shown = _show_properties({unit}, _PROPERTIES)
    return _service(shown[0]) if len(shown) == 1 else None


def _live_services(
    expected: set[str], profile: BatchProfile | None,
) -> tuple[dict[str, Service], dict[str, str]]:
    listed = _service_listing(_command(
        "systemctl", "list-units", "--all", "--type=service",
        "--plain", "--no-legend", "--no-pager",
    ))
    if not listed or any(not _valid_unit(unit) for unit in expected):
        raise ValueError("systemd service inventory is empty or contains invalid names")
    names = listed | expected
    probes: dict[str, str] = {}
    if profile is not None:
        names.update(profile.exact_members)
        defaults = profile.template_probes
        if defaults:
            names.update(_batch_service_files(profile))
        if any(not _valid_unit(unit) for unit in names):
            raise ValueError("batch service inventory contains invalid systemd names")
        for original, template in defaults.items():
            probe = original
            attempt = 1
            while probe in names:
                attempt += 1
                probe = probe_name(template, attempt)
            probes[probe] = template
    services: dict[str, Service] = {}
    for values in _show_properties(names | probes.keys(), _PROPERTIES):
        service = _service(values)
        for alias in service.names:
            if alias in services and services[alias] != service:
                raise ValueError(f"{alias}: systemd returned inconsistent service identities")
            services[alias] = service
    missing = sorted((names | probes.keys()) - services.keys())
    if missing:
        raise ValueError(f"systemd did not return properties for: {', '.join(missing)}")
    # A probe must read the base template, not an alias of some other real
    # instance in the inventory. A colliding real instance keeps its own row.
    for probe, template in probes.items():
        if not services[probe].names.isdisjoint(names):
            raise ValueError(f"{template}: validation instance {probe} aliases a real service")
    return services, probes


def _live_slices(profile: BatchProfile) -> dict[str, Slice]:
    names = {group.unit for group in profile.groups}
    props = ("Id", "LoadState", "ActiveState", "ControlGroup", "MemoryHigh", "MemoryMax", "MemorySwapMax")
    slices: dict[str, Slice] = {}
    for values in _show_properties(names, props):
        unit = values.get("Id", "")
        if unit not in names or unit in slices:
            raise ValueError(f"{unit!r}: unexpected or duplicate systemd batch slice identity")
        slices[unit] = Slice(unit, *(values.get(prop, "") for prop in props[1:]))
    return slices


def listener_ports() -> set[int]:
    ports: set[int] = set()
    for line in _command("ss", "-H", "-ltn").splitlines():
        fields = line.split()
        if len(fields) < 5 or not fields[3].rpartition(":")[2].isdecimal():
            raise ValueError("could not identify the local port in ss output")
        ports.add(int(fields[3].rpartition(":")[2]))
    return ports


def cgroup_path(root: Path, control_group: str) -> Path:
    parts = control_group.split("/")
    if len(parts) < 2 or parts[0] or any(not part or part in {".", ".."} for part in parts[1:]):
        raise ValueError(f"invalid systemd ControlGroup: {control_group!r}")
    return root.joinpath(*parts[1:])


def _counter(path: Path, key: str | None = None) -> int:
    counters = path.read_text().strip()
    if key is not None:
        matches = [fields[1] for line in counters.splitlines()
                   if len(fields := line.split()) == 2 and fields[0] == key]
        counters = matches[0] if len(matches) == 1 else ""
    if not re.fullmatch(r"[0-9]+", counters):
        raise ValueError(f"{path}: invalid or missing {key or 'numeric counter'}")
    return int(counters)


def read_working_set(path: Path) -> int:
    before = path.stat()
    anon = _counter(path / "memory.stat", "anon")
    swap = _counter(path / "memory.swap.current")
    after = path.stat()
    if (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino):
        raise ValueError(f"{path}: cgroup was replaced during measurement")
    return anon + swap


def _direct_processes(path: Path) -> set[int]:
    return {int(pid) for pid in (path / "cgroup.procs").read_text().split()}


def _settled_processes(path: Path, direct: set[int], permitted: set[int]) -> set[int]:
    """Re-read briefly while extra processes are present.

    systemd forks a unit's first process in its own scope and moves it a moment
    later, so a manager scope can show a stranger for a few milliseconds. A
    process that is still there after the last re-read is returned and refused.
    """
    for _ in range(_SETTLE_ATTEMPTS):
        if not direct - permitted:
            break
        time.sleep(_SETTLE_DELAY_S)
        direct = _direct_processes(path)
    return direct


def _verify_root_processes(direct: set[int]) -> None:
    # Kernel threads and PID 1 can reside at the cgroup root. Any
    # other userspace process there has no managed service owner.
    for pid in direct - {1}:
        try:
            proc_stat = Path(f"/proc/{pid}/stat").read_text()
        except FileNotFoundError:
            continue  # the process exited after cgroup.procs
        flags = int(proc_stat.rsplit(")", 1)[1].split()[6])
        if not flags & 0x00200000:  # Linux PF_KTHREAD
            raise ValueError("unowned userspace process at the cgroup root")


def _vanished(path: Path) -> bool:
    """True only when the path is confirmed absent, never on another read error."""
    try:
        path.lstat()
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return False


def _unit_state(unit: str) -> tuple[str, str]:
    """Re-read one unit's ActiveState and SubState from systemd."""
    shown = _show_properties({unit}, ("Id", "ActiveState", "SubState"))
    if len(shown) != 1 or shown[0].get("Id") != unit or not shown[0].get("ActiveState"):
        raise ValueError(f"{unit}: systemd returned no state on re-check")
    return shown[0]["ActiveState"], shown[0].get("SubState", "")


def _stopped_after_listing(
    service: Service, path: Path, error: Exception,
    unit_state: Callable[[str], tuple[str, str]] | None,
) -> Service | None:
    """Return the stopped unit when its cgroup vanished because the unit exited.

    A short-lived unit can be listed with a ControlGroup and exit before its
    memory is read. Its cgroup is then gone and it uses no memory, so it is the
    same as a unit listed without a cgroup. Any other failure returns None and
    keeps its finding: another error, a cgroup that still exists, a unit that
    is still running, or a state systemd cannot confirm.
    """
    if unit_state is None or not isinstance(error, FileNotFoundError) or not _vanished(path):
        return None
    try:
        active, substate = unit_state(service.unit)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        return None
    if active in _STOPPING_ACTIVE:
        # Measured 2026-12-02 03:05Z (claude-credit-worker.service): systemd still
        # reported the unit as deactivating after its cgroup was removed. It has
        # stopped using memory; record it as stopped rather than as a gap.
        active, substate = "inactive", "dead"
    elif active not in _INACTIVE and substate not in _STOPPED_SUBSTATES:
        return None
    return replace(service, active=active, substate=substate, group="", main_pid=0)


def _child_cgroups(path: Path) -> dict[Path, int]:
    with os.scandir(path) as entries:
        return {path / entry.name: entry.inode() for entry in entries if entry.is_dir(follow_symlinks=False)}


@dataclass
class _CgroupInventory:
    root: Path
    rows: dict[str, Observation] = field(default_factory=dict)
    findings: list[str] = field(default_factory=list)
    populations: dict[Path, int] = field(default_factory=dict)
    children: dict[Path, dict[Path, int]] = field(default_factory=dict)
    permitted_pids: dict[Path, set[int]] = field(default_factory=dict)
    empty_leaves: set[Path] = field(default_factory=set)
    member_groups: dict[Path, BatchGroup] = field(default_factory=dict)

    def declared_member(self, path: Path) -> bool:
        group = self.member_groups.get(path.parent)
        return group is not None and group.member_for(path.name) is not None

    def undeclared_children(self, path: Path, children: dict[Path, int]) -> dict[Path, int]:
        """Children compared across samples. Declared members of a bounded batch
        slice start and stop on their timers inside its reserved ceiling."""
        return {child: inode for child, inode in children.items() if not self.declared_member(child)}

    def group(self, path: Path) -> str:
        return "/" if path == self.root else "/" + path.relative_to(self.root).as_posix()

    def record_error(self, path: Path, error: Exception) -> None:
        group = self.group(path)
        self.findings.append(f"{group}: cgroup inventory or memory unreadable: {error}")
        self.rows[group] = Observation("unowned", "unmeasured", group, None, None, str(error))

    def record_or_drop(self, path: Path, error: Exception) -> None:
        """Forget a cgroup removed after it was listed. It holds no memory.

        The parent's child list is still compared in verify(), so a cgroup
        that disappears after its parent was scanned is still reported there.
        """
        if not isinstance(error, FileNotFoundError) or not _vanished(path):
            self.record_error(path, error)
            return
        self.children.pop(path, None)
        self.permitted_pids.pop(path, None)
        self.empty_leaves.discard(path)
        self.rows.pop(self.group(path), None)

    def retained_leaf(self, path: Path, observed: int) -> None:
        if _counter(path / "cgroup.events", "populated") != 0:
            raise ValueError("unowned cgroup leaf is populated without visible direct processes")
        group = self.group(path)
        previous = self.rows.get(group)
        if observed and (previous is None or observed > (previous.working_set_bytes or 0)):
            self.rows[group] = Observation("retained", "observed", group, observed, None,
                                           "unpopulated cgroup retains anonymous or swapped memory")

    def sample(
        self, outer: set[Path], applications: set[Path], measure_charge: bool,
    ) -> AdmissionCut | None:
        """Read each disjoint root once. Per-service working sets are diagnostic."""
        started = datetime.now(timezone.utc).isoformat()
        path = self.root
        try:
            readings: dict[str, int] = {}
            for path in sorted(outer):
                readings[self.group(path)] = read_working_set(path)
            retained = 0
            for path in sorted(self.empty_leaves):
                group = self.group(path)
                value = readings[group] if group in readings else read_working_set(path)
                self.retained_leaf(path, value)
                retained += value
            charge = None
            if measure_charge:
                charge = 0
                for path in sorted(applications):
                    charge += _counter(path / "memory.current")
        except (OSError, ValueError) as error:
            self.record_error(path, error)
            return None
        return AdmissionCut(started, datetime.now(timezone.utc).isoformat(), readings, charge, retained)

    def verify(self) -> None:
        for path, population in self.populations.items():
            try:
                if _counter(path / "cgroup.events", "populated") != population:
                    raise ValueError("cgroup population changed during admission samples")
            except (OSError, ValueError) as error:
                self.record_error(path, error)
        for path, initial in self.children.items():
            try:
                if path == self.root:
                    _verify_root_processes(_direct_processes(path))
                elif path in self.permitted_pids:
                    permitted = self.permitted_pids[path]
                    if _settled_processes(path, _direct_processes(path), permitted) - permitted:
                        raise ValueError("unowned processes appeared during ownership reconciliation")
                current = self.undeclared_children(path, _child_cgroups(path))
                if current != self.undeclared_children(path, initial):
                    raise ValueError("cgroup children changed during ownership reconciliation")
            except (OSError, ValueError, IndexError) as error:
                self.record_error(path, error)


def _unowned_cgroups(
    root: Path, owners: set[Path], bounded_slices: set[Path],
    member_groups: dict[Path, BatchGroup] | None = None,
) -> _CgroupInventory:
    """Verify process ownership separately from hierarchical memory accounting."""
    inventory = _CgroupInventory(root, member_groups={
        path: group for path, group in (member_groups or {}).items() if path in bounded_slices
    })
    load_paths: set[Path] = set()
    pending = [root]
    while pending:
        path = pending.pop()
        group = inventory.group(path)
        try:
            if path != root and path not in owners and inventory.declared_member(path):
                # A declared member that started after systemd was listed. The
                # bounded slice's ceiling already reserves its memory.
                continue
            load = None if path == root else _load_kind(group)
            if load is not None:
                if load.startswith("login"):
                    unknown = sorted(child.name for child in _child_cgroups(path)
                                     if not _LOGIN_CHILD.fullmatch(child.name))
                    if unknown:
                        raise ValueError(f"undeclared cgroup in login slice: {unknown[0]}")
                observed = read_working_set(path)
                inventory.rows[group] = Observation("load", "observed", group, observed, None, load)
                load_paths.add(path)
                continue
            children = _child_cgroups(path)
            inventory.children[path] = children
            pending.extend(child for child in children if child not in owners)
            direct = _direct_processes(path)
            if path == root:
                _verify_root_processes(direct)
                continue
            if group == "/init.scope" and 1 in direct and not children:
                direct = _settled_processes(path, direct, {1})
            if group == "/init.scope" and direct == {1} and not children:
                inventory.permitted_pids[path] = {1}  # the systemd manager itself
                continue
            if direct:
                observed = read_working_set(path)
                reason = "unowned cgroup with processes"
                inventory.rows[group] = Observation("unowned", "observed", group, observed, None, reason)
                inventory.findings.append(f"{group}: {reason}")
                continue
            inventory.permitted_pids[path] = set()
            if path in bounded_slices:
                continue  # Its finite kernel ceiling already reserves retained charge.
            if any(parent in bounded_slices for parent in path.parents):
                if not any(path in owner.parents for owner in owners):
                    raise ValueError("undeclared cgroup below batch slice")
                continue  # Membership validation covers the service owners beneath it.
            if not children:
                inventory.empty_leaves.add(path)
        except (OSError, ValueError, IndexError) as error:
            inventory.record_or_drop(path, error)
    for path in sorted((inventory.children.keys() | owners) - {root}):
        if any(parent in load_paths or parent in inventory.member_groups for parent in path.parents):
            continue  # Running work in a declared place may start or stop between samples.
        try:
            value = _counter(path / "cgroup.events", "populated")
            if value not in {0, 1}:
                raise ValueError("invalid cgroup population")
            inventory.populations[path] = value
        except (OSError, ValueError) as error:
            inventory.record_or_drop(path, error)
    return inventory


_RELEASE_KEYS = frozenset(_ReleaseCappedOptions.__annotations__) | {"unit", "reason"}
_LIVE_ONLY = frozenset({"owner", "oneshot"})


def release_cap_bytes(entry: ReleaseCappedUnit) -> int | None:
    """Validate one `release_capped:` row and return its declared cap.

    Two modes, told apart by `owner`:
      - declared: no owner; a finite memory_max the loaded unit must equal.
      - live: an owner and no number. The unit file is the one home of the cap,
        so the loaded MemoryMax is read and reserved; returns None.
    A live row carrying a number or a stand_in (two homes for one cap), an
    unknown key, or a non-boolean `oneshot` is refused.
    """
    unit = entry.get("unit")
    unknown = sorted(set(entry) - _RELEASE_KEYS)
    if unknown:
        raise ValueError(f"release-capped: {unit!r} has unsupported keys {unknown}")
    if "port" in entry:
        port = cast(object, entry["port"])  # YAML: checked, not trusted
        if isinstance(port, bool) or not isinstance(port, int) or not 0 < port < 65536:
            raise ValueError(f"release-capped: {unit!r} port must be a TCP port number")
    if "owner" in entry:
        owner = cast(object, entry["owner"])  # YAML: checked, not trusted
        if not isinstance(owner, str) or not owner.strip():
            raise ValueError(f"release-capped: {unit!r} owner must name where the cap is set")
        numbers = sorted(set(entry) & {"memory_max", "stand_in"})
        if numbers:
            raise ValueError(f"release-capped: live-mode {unit!r} reads its cap from its owner; "
                             f"remove {numbers}")
        if "oneshot" in entry and cast(object, entry["oneshot"]) is not True:
            raise ValueError(f"release-capped: {unit!r} oneshot must be true or absent")
        return None
    if _LIVE_ONLY & set(entry):
        raise ValueError(f"release-capped: {unit!r} oneshot is a live-mode key; declare an owner")
    match = _SIZE.fullmatch(str(entry.get("memory_max", "")).strip())
    if match is None:
        raise ValueError(f"release-capped: {unit!r} needs a finite memory_max or an owner")
    return int(match.group(1)) * _SIZE_UNITS[match.group(2)]


#: The owner of a self-capped row: the unit's own loaded unit file.
SELF_CAPPED_OWNER = "its own unit file (no budget row)"
SELF_CAPPED_REASON = "self-capped: finite MemoryHigh/MemoryMax in its own unit file, reserved as loaded"


def self_capped_row(unit: str, oneshot: bool) -> ReleaseCappedUnit:
    """The live-mode row for an in-scope unit that has no budget row.

    WHY (2026-12-21). Every new job installed from another repository needed a
    hand-kept row here before the dashboard could deploy; three Praxis health
    pings without one refused every deploy. A unit that carries its own finite
    MemoryHigh/MemoryMax is judged by release_cap_verdict() exactly as a
    live-mode row, and its loaded MemoryMax is reserved the same way: a service
    in the T1-1 sum, a one-shot in batch headroom. Each template instance is its
    own unit and reserves its own cap. A unit whose verdict is not ok keeps the
    unclassified refusal.
    """
    row = ReleaseCappedUnit(unit=unit, reason=SELF_CAPPED_REASON, owner=SELF_CAPPED_OWNER)
    if oneshot:
        row["oneshot"] = True
    return row


def release_rows(spec: ObservationSpec, snapshot: Snapshot | None = None) -> list[ReleaseCappedUnit]:
    """The budget's release_capped rows, plus the snapshot's self-capped rows."""
    rows = list(spec.get("release_capped") or [])
    if snapshot is not None:
        rows.extend(snapshot.self_capped.values())
    return rows


def release_capped_caps(spec: ObservationSpec, snapshot: Snapshot | None = None) -> dict[str, int | None]:
    """Every release-capped unit's declared cap; None for a live-mode row."""
    return {entry["unit"]: release_cap_bytes(entry) for entry in release_rows(spec, snapshot)}


def live_release_oneshots(spec: ObservationSpec, snapshot: Snapshot | None = None) -> set[str]:
    """Live-mode one-shots: reserved in batch headroom, not in the T1-1 sum."""
    return {entry["unit"] for entry in release_rows(spec, snapshot)
            if release_cap_bytes(entry) is None and entry.get("oneshot")}


_STAND_IN_PREFIX = re.compile(r"[A-Za-z0-9_.-]+-")
_STAND_IN_RUN = r"[0-9a-f]{12}\.service"


def release_stand_ins(spec: ObservationSpec) -> list[tuple[re.Pattern[str], str]]:
    """(pattern, production unit) for each release-capped unit whose release declares
    qualification-drill stand-ins.

    WHY (Gen, 2026-12-09 01:20Z). The Gen release's qualification drill stops the
    four production units and runs a stand-in for each as a transient unit named
    `ne-qualify-<role>-<run id>.service`, with the production unit's own MemoryMax.
    Unclassified, every stand-in refused host admission while the drill ran, and the
    drill's own sends then read that refusal: a drill passed only when its sends beat
    the 30 s verdict rewrite, and the 01:20Z activation lost that race. A stand-in is
    admitted only as its production unit's substitute: the same declared cap, exactly,
    and only while the production unit is stopped, so the one declared reservation is
    never held twice and the T1-1 aggregate is unchanged.
    """
    found: list[tuple[re.Pattern[str], str]] = []
    for entry in spec.get("release_capped") or []:
        release_cap_bytes(entry)  # a live row carrying a stand_in refuses here
        prefix = cast(object, entry.get("stand_in"))  # YAML: checked, not trusted
        if prefix is None:
            continue
        if not isinstance(prefix, str) or not _STAND_IN_PREFIX.fullmatch(prefix):
            raise ValueError(f"release-capped: {entry.get('unit')!r} stand_in must be a unit-name prefix ending in '-'")
        found.append((re.compile(re.escape(prefix) + _STAND_IN_RUN), entry["unit"]))
    return found


# ── release_cap_verdict: the only path that admits or refuses a release cap ──
#
# Every mode reads release caps through this one function: --preflight (and so
# the installer, which runs it on every deploy), --installed and --sample. A
# refusal carries a kind and which value it was about, both chosen here; the
# rejected value itself is never kept, recorded or printed.
_PAGE = os.sysconf("SC_PAGE_SIZE")
# Loaded byte limits: a positive decimal of at most 13 digits (1 TiB is 13),
# checked before int(). `infinity` and a missing value are their own kinds.
_LOADED_BYTES = re.compile(r"[1-9][0-9]{0,12}", re.ASCII)
_CAP_KEYS = ("MemoryMax", "MemoryHigh")
_KERNEL_FILES = {"MemoryMax": "memory.max", "MemoryHigh": "memory.high"}
#: Bounded wait before the one re-read of a mismatch (systemd may be mid-apply).
MISMATCH_RETRY_S = 2.0


@dataclass(frozen=True)
class CapVerdict:
    """A release cap admitted (kind "ok", bytes set) or refused (bytes None).

    kind: ok, not_loaded, missing, infinity, unparsable, below_page,
    high_above_max, unreloaded, mismatch, unreadable or overlap.
    """
    unit: str
    bytes: int | None
    kind: str
    where: str = ""

    @property
    def ok(self) -> bool:
        return self.kind == "ok"

    @property
    def finding(self) -> str:
        return f"release cap unknown: {self.unit}: {self.where}: {self.kind}"


class _Refused(Exception):
    def __init__(self, kind: str, where: str) -> None:
        super().__init__(kind)
        self.kind, self.where = kind, where


def _loaded_bytes(raw: str, where: str) -> int:
    if not raw:
        raise _Refused("missing", where)
    if raw == "infinity":
        raise _Refused("infinity", where)
    if not _LOADED_BYTES.fullmatch(raw):
        raise _Refused("unparsable", where)
    value = int(raw)
    if value < _PAGE:
        raise _Refused("below_page", where)
    return value


def _on_disk_caps(service: Service) -> dict[str, int | None]:
    """The last `[Service]` MemoryMax/MemoryHigh across FragmentPath then
    DropInPaths, in systemd's order. None is `infinity` or never set."""
    if not service.fragment.startswith("/"):
        raise _Refused("unreadable", "FragmentPath")
    drop_ins = service.drop_in_paths.split(" ") if service.drop_in_paths else []
    # systemctl prints DropInPaths space-separated: a path with whitespace would
    # split into pieces that are not each an absolute .conf path, and refuses.
    if any(not path.startswith("/") or not path.endswith(".conf") for path in drop_ins):
        raise _Refused("unparsable", "DropInPaths")
    caps: dict[str, int | None] = {key: None for key in _CAP_KEYS}
    for path in [service.fragment, *drop_ins]:
        try:
            text = Path(path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            raise _Refused("unreadable", "unit files") from None
        section = ""
        for line in text.splitlines():
            line = line.strip()
            if not line or line[0] in "#;":
                continue
            if line.endswith("\\"):  # a continuation could carry a cap into another key
                raise _Refused("unparsable", "unit files")
            if line.startswith("[") and line.endswith("]"):
                section = line
                continue
            key, sep, value = line.partition("=")
            key, value = key.strip(), value.strip()
            if section != "[Service]" or not sep or key not in _CAP_KEYS:
                continue
            if value == "infinity":
                caps[key] = None
                continue
            match = _SIZE.fullmatch(value)
            if match is None:  # empty, percentage, fraction, specifier, other suffix
                raise _Refused("unparsable", f"on-disk {key}")
            caps[key] = int(match.group(1)) * _SIZE_UNITS[match.group(2)]
    return caps


def _kernel_caps(root: Path, group: str) -> dict[str, int] | None:
    """memory.max/memory.high the kernel enforces now; None only if the cgroup
    directory itself is gone (the unit stopped). A cgroup without the files
    (memory controller off) enforces no cap and refuses."""
    caps: dict[str, int] = {}
    try:
        directory = cgroup_path(root, group)
    except ValueError:
        raise _Refused("unparsable", "ControlGroup") from None
    for key, name in _KERNEL_FILES.items():
        try:
            raw = (directory / name).read_text().strip()
        except FileNotFoundError:
            if not directory.is_dir():
                return None
            raise _Refused("missing", f"kernel {name}") from None
        except OSError:
            raise _Refused("unreadable", f"kernel {name}") from None
        if raw == "max":
            raise _Refused("infinity", f"kernel {name}")
        if not re.fullmatch(r"[0-9]{1,13}", raw):
            raise _Refused("unparsable", f"kernel {name}")
        caps[key] = int(raw)
    return caps


def _page_down(value: int) -> int:
    return value - value % _PAGE


def _live_cap(service: Service, root: Path, running: bool) -> int:
    """Admit a live-mode cap: loaded = unit files on disk, and for a running
    unit also = the kernel's (page-aligned, as systemd 252
    unit_compare_memory_limit compares them). NeedDaemonReload must be `no`."""
    if service.load != "loaded":
        raise _Refused("not_loaded", "LoadState")
    loaded = {key: _loaded_bytes(raw, f"loaded {key}")
              for key, raw in (("MemoryMax", service.memory_max), ("MemoryHigh", service.memory_high))}
    if loaded["MemoryHigh"] > loaded["MemoryMax"]:
        raise _Refused("high_above_max", "loaded MemoryHigh")
    if service.need_daemon_reload != "no":
        raise _Refused("unreloaded", "NeedDaemonReload")
    on_disk = _on_disk_caps(service)
    for key in _CAP_KEYS:
        if on_disk[key] != loaded[key]:
            raise _Refused("mismatch", f"loaded {key} vs unit files")
    if running:
        if not service.group:  # no cgroup to read: the kernel cap is unverified
            raise _Refused("missing", "ControlGroup")
        kernel = _kernel_caps(root, service.group)
        for key in _CAP_KEYS if kernel is not None else ():
            assert kernel is not None
            if _page_down(kernel[key]) != _page_down(loaded[key]):
                raise _Refused("mismatch", f"kernel {_KERNEL_FILES[key]} vs loaded {key}")
    return loaded["MemoryMax"]


def _declared_cap(service: Service, declared: int, running: bool) -> int:
    if service.load == "not-found" or (service.load == "masked" and not running):
        if running:
            raise _Refused("not_loaded", "running without a unit file")
        return declared  # not installed: holds no memory, the declared cap is reserved
    if service.load != "loaded":
        raise _Refused("not_loaded", "LoadState")
    if _loaded_bytes(service.memory_max, "loaded MemoryMax") != declared:
        raise _Refused("mismatch", "loaded MemoryMax vs declared")
    return declared


def release_cap_verdict(
    row: ReleaseCappedUnit, service: Service | None, root: Path, *, running: bool,
    unit: str | None = None, production: Service | None = None, stand_in: bool = False,
    reread: Callable[[], Service | None] | None = None,
) -> CapVerdict:
    """The one decision on a release-capped unit's cap.

    `row` is the budget row; `unit` names a qualification-drill stand-in of it
    (`stand_in`, with its `production` unit), else the row's own unit. A
    mismatch is read once more after MISMATCH_RETRY_S, with `reread` giving
    systemd's current view, before it refuses. The re-read is judged afresh:
    a unit that started during the wait gets the kernel comparison. The
    verdict's bytes come from the read it admitted, and are the only value a
    caller may publish.
    """
    name = unit or row["unit"]
    declared = release_cap_bytes(row)

    def decide(current: Service | None, running: bool) -> CapVerdict:
        try:
            if current is None:
                raise _Refused("not_loaded", "systemd inventory")
            cap = (_live_cap(current, root, running) if declared is None
                   else _declared_cap(current, declared, running))
            if stand_in:
                if production is None:
                    raise _Refused("not_loaded", "production unit")
                if production.active not in _INACTIVE or production.main_pid:
                    raise _Refused("overlap", "production unit running")
            return CapVerdict(name, cap, "ok")
        except _Refused as refused:
            return CapVerdict(name, None, refused.kind, refused.where)

    verdict = decide(service, running)
    if verdict.kind == "mismatch":
        time.sleep(MISMATCH_RETRY_S)
        current = reread() if reread is not None else service
        verdict = decide(current, current is not None and (bool(current.group) or _consuming(current)))
    return verdict


def _declared_classes(spec: ObservationSpec) -> dict[str, tuple[str, str | None]]:
    classes: dict[str, tuple[str, str | None]] = {}
    release_capped_caps(spec)  # a malformed cap refuses before anything is measured
    release_stand_ins(spec)  # and so does a malformed stand-in prefix
    groups = (
        ("application", [(row["unit"], None) for row in spec["services"]]),
        ("batch", [(row["unit"], None) for row in spec.get("timer_jobs") or []]),
        ("release-capped", [(row["unit"], row.get("reason")) for row in spec.get("release_capped") or []]),
        ("observe-only", [(row["unit"], row.get("reason")) for row in spec.get("observe_only") or []]),
        ("infrastructure", [(row["unit"], row.get("reason")) for row in spec.get("infrastructure_services") or []]),
    )
    for group, entries in groups:
        for unit, reason in entries:
            if not _valid_unit(unit) or unit in classes:
                raise ValueError(f"{group}: invalid or duplicate service {unit!r}")
            if group in {"observe-only", "infrastructure", "release-capped"} and not reason:
                raise ValueError(f"{group}: {unit} needs an observation rationale")
            classes[unit] = group, reason
    if not any(category == "application" for category, _ in classes.values()):
        raise ValueError("memory budget declares no application services")
    return classes


def _paused(
    service: Service, pause: WorkloadPause, known_paths: set[Path], ports: set[int],
) -> bool:
    if (service.active != "inactive" or service.group or service.main_pid
            or any(path.name in service.names for path in known_paths)
            or pause.port in ports):
        return False
    if service.load == "not-found" and not service.enablement:
        verify_pause_guard(service.unit)
        return True
    return (
        service.load in {"loaded", "masked"}
        and service.enablement in {"disabled", "masked", "static", "indirect"}
    )


def _slice_path(
    group: BatchGroup, live: Slice | None, root: Path, errors: list[str],
) -> tuple[Path, int, int] | None:
    if live is None or live.unit != group.unit or live.load != "loaded" or not live.active:
        errors.append(f"{group.unit}: batch slice identity/state is missing or not loaded")
        return None
    expected = "/" + "/".join(group.slice_hierarchy)
    path = cgroup_path(root, expected)
    if live.group != expected and (live.group or live.active not in _INACTIVE):
        errors.append(f"{group.unit}: unexpected or missing ControlGroup {live.group!r}, expected {expected}")
        return None
    limits = (
        (live.memory_high, group.memory_high_mib * MIB),
        (live.memory_max, group.memory_max_mib * MIB),
        (live.memory_swap_max, group.memory_swap_max_mib * MIB),
    )
    # No zip(strict=True): install-resource-limits.sh runs this under the box's
    # system python3, which is older than 3.10, and the TypeError there refused
    # every dashboard deploy (alpha-engine-config-I14284).
    if len(limits) != len(_SLICE_LIMITS):
        raise ValueError("slice limit table and readings differ in length")
    for (prop, _), (loaded, wanted) in zip(_SLICE_LIMITS, limits):
        if loaded != str(wanted):
            errors.append(f"{group.unit}: loaded {prop} {loaded!r} differs from {wanted} bytes")
    try:
        before = path.stat()
    except FileNotFoundError:
        if not live.group and live.active in _INACTIVE:
            return None
        errors.append(f"{group.unit}: live ControlGroup {expected} is missing")
        return None
    except OSError as error:
        errors.append(f"{group.unit}: live ControlGroup unreadable: {error}")
        return None
    if not live.group:
        errors.append(f"{group.unit}: ControlGroup is unassigned but {expected} exists")
    for (_, filename), (_, wanted) in zip(_SLICE_LIMITS, limits):
        try:
            actual = _counter(path / filename)
        except (OSError, ValueError) as error:
            errors.append(f"{group.unit}: {filename} unreadable: {error}")
        else:
            if actual != wanted:
                errors.append(f"{group.unit}: kernel {filename} {actual} differs from {wanted} bytes")
    # Lowering memory.max or memory.swap.max need not reclaim already charged
    # bytes immediately. Each controller must fit its own reserved share.
    for filename, maximum in (("memory.current", group.memory_max_mib * MIB),
                              ("memory.swap.current", group.memory_swap_max_mib * MIB)):
        try:
            current = _counter(path / filename)
        except (OSError, ValueError) as error:
            errors.append(f"{group.unit}: {filename} unreadable: {error}")
        else:
            if current > maximum:
                errors.append(f"{group.unit}: {filename} {current} exceeds reserved {maximum} bytes")
    try:
        after = path.stat()
        if (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino):
            raise ValueError("cgroup was replaced during limit verification")
    except (OSError, ValueError) as error:
        errors.append(f"{group.unit}: live ControlGroup unreadable: {error}")
    return path, before.st_dev, before.st_ino


def _batch_membership(
    profile: BatchProfile, slices: dict[str, Slice], services: dict[str, Service],
    classes: dict[str, tuple[str, str | None]], root: Path, owners: dict[Path, str],
    template_probes: dict[str, str], probe_only: set[str],
) -> tuple[dict[str, BatchObservation], set[str], dict[str, tuple[Path, int, int] | None]]:
    errors: dict[str, list[str]] = {group.unit: [] for group in profile.groups}
    members: dict[str, dict[str, str]] = {group.unit: {} for group in profile.groups}
    paths: dict[str, Path | None] = {}
    proofs: dict[str, tuple[Path, int, int] | None] = {}
    qualified: set[str] = set()
    for group in profile.groups:
        errors_for_group = errors[group.unit]
        proof = _slice_path(group, slices.get(group.unit), root, errors_for_group)
        proofs[group.unit] = proof
        path = proof[0] if proof is not None else None
        paths[group.unit] = path
        if path is not None:
            owner = next((owners[parent] for parent in (path, *path.parents) if parent in owners), None)
            if owner is not None:
                errors_for_group.append(f"{group.unit}: batch slice ControlGroup conflicts with {owner}")
        for name in sorted(group.members & profile.exact_members):
            if name not in services:
                errors_for_group.append(f"{group.unit}: {name} has no loaded systemd inventory entry")
        for probe, template in sorted(template_probes.items()):
            if template in group.members and probe not in services:
                errors_for_group.append(f"{group.unit}: {template} has no systemd template readback")

    for service in {entry.unit: entry for entry in services.values()}.values():
        matches = [(group.unit, names) for group in profile.groups if (
            names := {name for alias in service.names if (name := group.member_for(alias)) is not None}
        )]
        path = None
        if service.group:
            try:
                path = cgroup_path(root, service.group)
            except ValueError:
                path = None  # The common ownership scan already reports the invalid path.
        containing = {
            unit for unit, parent in paths.items() if path is not None and parent is not None
            and (path == parent or parent in path.parents)
        }
        assigned = {unit for unit, _ in matches}
        for unit in sorted(((containing | {service.slice_unit}) & errors.keys()) - assigned):
            errors[unit].append(f"{unit}: {service.unit} is an undeclared batch service")
        if not matches:
            continue
        # A service can resolve to several aliases or template families. It
        # must have a single declaration, even when both choose the same slice.
        if len(matches) != 1 or len(matches[0][1]) != 1:
            for unit in sorted(assigned):
                errors[unit].append(f"{unit}: {service.unit} resolves to multiple batch members")
            continue
        unit, declarations = matches[0]
        declaration = next(iter(declarations))
        probe = service.unit in probe_only
        identity = f"{declaration} via {service.unit}" if probe else service.unit
        prefix = f"{unit}: {identity}"
        slice_path = paths[unit]
        if service.load == "not-found" and not (
            probe or service.group or service.main_pid or _consuming(service)
            or (slice_path is not None and (slice_path / service.unit).exists())
        ):
            # Named ahead of its install. Neither systemd nor the slice's tree shows it
            # running, and the slice's whole ceiling is reserved with or without it.
            continue
        issue: str | None = None
        if any(classes.get(alias, ("", None))[0] == "application" for alias in service.names):
            issue = "application service cannot be a batch member"
        elif service.load != "loaded":
            issue = "batch member is not loaded"
        elif service.kind != "oneshot":
            issue = "batch member must have Type=oneshot"
        elif service.slice_unit != unit:
            issue = f"configured Slice {service.slice_unit!r} differs from {unit}"
        elif service.group and (path is None or unit not in containing or path == paths[unit]):
            issue = f"ControlGroup {service.group!r} is not below the batch slice ControlGroup"
        elif not service.group and (
            service.main_pid
            or _consuming(service)
        ):
            issue = "live batch member has no ControlGroup"
        elif probe and (service.group or service.active not in _INACTIVE):
            issue = "template validation instance unexpectedly has live state"
        if issue is not None:
            errors[unit].append(f"{prefix}: {issue}")
        elif not probe:
            qualified.add(service.unit)
            members[unit][service.unit] = declaration

    observations: dict[str, BatchObservation] = {}
    for group in profile.groups:
        path = paths[group.unit]
        group_errors = errors[group.unit]
        observations[group.unit] = BatchObservation(
            group.reserved_mib, None if group_errors else group.reserved_mib,
            "/" + path.relative_to(root).as_posix() if path is not None else None,
            members[group.unit], group_errors,
        )
    return observations, qualified, proofs


def reconcile(
    spec: ObservationSpec, services: dict[str, Service], pauses: dict[str, WorkloadPause],
    root: Path = CGROUP_ROOT, ports: set[int] | None = None, *,
    profile: BatchProfile | None = None, slices: dict[str, Slice] | None = None,
    template_probes: dict[str, str] | None = None,
    unit_state: Callable[[str], tuple[str, str]] | None = None,
    refresh: Callable[[str], Service | None] | None = None,
) -> Snapshot:
    """Report coverage and working set. Every incomplete snapshot blocks admission.

    `unit_state` re-reads a unit whose cgroup vanished before its memory was
    read. Without it, that unit keeps its finding. `refresh` re-reads one unit
    from systemd for release_cap_verdict()'s single retry of a mismatch.
    """
    classes = _declared_classes(spec)
    findings: list[str] = []
    rows: dict[str, Observation] = {}
    admission_findings: list[str] = []
    paths: dict[str, Path] = {}
    owners: dict[Path, str] = {}
    ownership_conflicts: dict[Path, str] = {}
    if template_probes is None:
        template_probes = profile.template_probes if profile is not None else {}
    probes = {services[probe].unit for probe in template_probes if probe in services}
    unique = {service.unit: service for service in services.values() if service.unit not in probes}
    aliases = {alias: service.unit for alias, service in services.items() if service.unit not in probes}
    declared_timers = {entry["unit"] for entry in spec.get("timers") or []}
    for service in unique.values():
        if not service.group:
            continue
        try:
            path = cgroup_path(root, service.group)
        except ValueError as error:
            findings.append(f"{service.unit}: {error}")
            continue
        if path in owners:
            owner = owners[path]
            detail = f"{service.group}: conflicting owners {owner} and {service.unit}"
            findings.append(detail)
            ownership_conflicts[path] = detail
            rows[owner] = Observation("unclassified", "unmeasured", service.group, None, None, detail)
            rows[service.unit] = rows[owner]
        owners[path] = service.unit
        paths.update({alias: path for alias in service.names})
    for path, unit in owners.items():
        parent = next((owners[p] for p in path.parents if p in owners), None)
        if parent is not None:
            detail = f"{unit}: ControlGroup is already covered by parent service {parent}"
            findings.append(detail)
            ownership_conflicts[path] = detail
            rows[unit] = Observation("unclassified", "unmeasured", str(path), None, None)

    batch_groups: dict[str, BatchObservation] = {}
    qualified: set[str] = set()
    proofs: dict[str, tuple[Path, int, int] | None] = {}
    if profile is not None:
        batch_groups, qualified, proofs = _batch_membership(
            profile, slices or {}, services, classes, root, owners, template_probes, probes,
        )
    bounded = {proof[0] for unit, proof in proofs.items() if proof and not batch_groups[unit].findings}
    member_groups: dict[Path, BatchGroup] = {}
    for batch_group in profile.groups if profile is not None else ():
        proof = proofs.get(batch_group.unit)
        if proof is not None:
            member_groups[proof[0]] = batch_group
    inventory = _unowned_cgroups(root, set(owners), bounded, member_groups)
    applications = {
        path for path, unit in owners.items()
        if any(classes.get(alias, ("", None))[0] == "application" for alias in unique[unit].names)
    }
    # An ordinary top-level slice includes all its descendants and retained
    # charges. A service attached directly below root contributes if budgeted
    # as an application. A separately bounded top-level batch is reserved once.
    # With a nested batch the outer reading includes its present usage. Keep
    # that conservative overlap with its future reserve: no local counter
    # safely separates its unbounded siblings from the parent on this kernel.
    outer = {
        child for child in inventory.children.get(root, {})
        if child in applications or (inventory.permitted_pids.get(child) == set() and child not in bounded)
    }
    measure_charge = profile is not None or bool(spec.get("timer_jobs"))
    first = inventory.sample(outer, applications, measure_charge)
    known_paths = set(owners) | inventory.children.keys()
    mandatory = {unit for unit, (category, _) in classes.items() if category in _MANDATORY_CLASSES}
    stand_ins = release_stand_ins(spec)
    rows_by_unit = {row["unit"]: row for row in spec.get("release_capped") or []}
    cap_verdicts: dict[str, CapVerdict] = {}
    self_capped: dict[str, ReleaseCappedUnit] = {}

    def judge_cap(unit: str, owner: str, service: Service | None, running: bool, stand_in: bool) -> CapVerdict:
        """Run release_cap_verdict() and record it. A refusal goes to admission
        only, never to the population findings, so it keeps one alert identity
        whether or not the unit is running."""
        verdict = release_cap_verdict(
            rows_by_unit[owner], service, root, running=running, unit=unit,
            production=services.get(owner) if stand_in else None, stand_in=stand_in,
            reread=functools.partial(refresh, unit) if refresh is not None else None,
        )
        cap_verdicts[unit] = verdict
        if not verdict.ok:
            admission_findings.append(verdict.finding)
        return verdict

    mandatory.update(unit for unit in pauses if unit.endswith(".service"))
    for unit in sorted(mandatory | unique.keys()):
        service = services.get(unit)
        if service is None:
            findings.append(f"{unit}: no systemd inventory entry")
            cap_kind = None
            if unit in rows_by_unit:
                cap_kind = judge_cap(unit, unit, None, False, False).kind
            rows[unit] = Observation("unclassified", "unmeasured", None, None, None, cap_kind=cap_kind)
            continue
        if service.unit != unit or unit in rows:
            continue
        declarations = service.names.intersection(classes)
        pause_names = service.names.intersection(pauses)
        classes_of_aliases = {classes[name][0] for name in declarations}
        equivalent_platform_aliases = classes_of_aliases == {"infrastructure"}
        if (len(declarations) > 1 and not equivalent_platform_aliases) or len(pause_names) > 1:
            findings.append(f"{unit}: aliases have multiple memory or pause declarations")
        declared = sorted(declarations)
        paused = sorted(pause_names)
        category, reason = classes[declared[0]] if declared else ("unclassified", None)
        stand_in_for = None
        if category == "unclassified":
            stand_in_for = next((owner for pattern, owner in stand_ins if pattern.fullmatch(unit)), None)
            if stand_in_for is not None:
                category, reason = "release-capped", f"qualification-drill stand-in for {stand_in_for}"
        if category == "unclassified" and unit in qualified:
            category = "batch"
        if category == "unclassified" and _in_login_slice(service.group):
            category, reason = "load", "login session counted as measured load"
        live_max = service.memory_max or None
        group = service.group or None
        path = paths.get(unit)
        working = None
        state = "unmeasured"
        if paused:
            pause = pauses[paused[0]]
            try:
                approved = _paused(service, pause, known_paths, ports or set())
            except (OSError, RuntimeError, ValueError) as error:
                findings.append(f"{unit}: pause guard unreadable: {error}")
                approved = False
            if approved:
                if service.load == "not-found":
                    live_max = None
                if not declared:
                    category = "paused-oneshot" if service.kind == "oneshot" else "paused-application"
                pause_note = f"{pause.provenance}: {pause.reason}"
                if category == "paused-application" and not (live_max and re.fullmatch(r"[1-9][0-9]*", live_max)):
                    pause_note += "; resume requires a declared finite MemoryMax"
                    live_max = None
                cap_kind = None
                if category == "release-capped" and declared:
                    # Paused, it holds no memory, but resuming it must still fit:
                    # its cap is judged and reserved like a stopped one's.
                    verdict = judge_cap(unit, declared[0], service, False, False)
                    cap_kind = verdict.kind
                    live_max = str(verdict.bytes) if verdict.ok and service.load == "loaded" else None
                rows[unit] = Observation(category, "declared-off", None, 0, live_max, pause_note, service.load,
                                         cap_kind)
                continue
            findings.append(f"{unit}: declared pause does not match systemd, cgroup or listener state")
        if path is not None:
            try:
                working = read_working_set(path)
            except (OSError, ValueError) as error:
                stopped = _stopped_after_listing(service, path, error, unit_state)
                if stopped is None:
                    findings.append(f"{unit}: working set unreadable: {error}")
                else:
                    service, path, group = stopped, None, None
            else:
                state = "observed"
        if path is None and (service.active in _INACTIVE or service.substate in _NO_PROCESS_SUBSTATES):
            state = "between-runs" if service.kind == "oneshot" else "inactive"
            if category == "application":
                findings.append(f"{unit}: application has no cgroup and is not verified paused")
        elif path is None:
            findings.append(f"{unit}: {service.active} service has no readable ControlGroup")
        consuming = _consuming(service)
        live = path is not None or consuming
        installed_application = (
            service.fragment.startswith(_LOCAL_UNITS) or bool(service.triggered_by & declared_timers)
        )
        cap_kind = None
        if category == "unclassified" and (live or installed_application):
            # Same scope as before: only a live or installed unit is judged.
            # Admitted only with a finite cap reserved; anything else refuses.
            own = self_capped_row(unit, service.kind == "oneshot")
            verdict = release_cap_verdict(
                own, service, root, running=live,
                reread=functools.partial(refresh, unit) if refresh is not None else None,
            )
            if verdict.ok:
                category, reason = "release-capped", own["reason"]
                self_capped[unit] = own
                cap_verdicts[unit] = verdict
                cap_kind, live_max = verdict.kind, str(verdict.bytes)
            else:
                if service.kind == "oneshot":
                    category = "unbudgeted-oneshot"
                    reason = "one-shot has no peak/headroom declaration; a point sample cannot establish its peak"
                else:
                    reason = "service has no declared memory classification"
                reason += f" (own unit-file cap {verdict.where}: {verdict.kind})"
                admission_findings.append(f"{unit}: {reason}")
                if live:
                    findings.append(f"{unit}: {reason}")
        if category == "release-capped" and (declared or stand_in_for):
            capped = declared[0] if declared else stand_in_for
            assert capped is not None
            verdict = judge_cap(unit, capped, service, live, stand_in_for is not None)
            cap_kind = verdict.kind
            # The verdict is the one source of the published cap: its bytes come
            # from the read it admitted, never from an earlier, rejected read.
            live_max = str(verdict.bytes) if verdict.ok and service.load == "loaded" else None
        rows[unit] = Observation(category, state, group, working, live_max, reason, service.load, cap_kind)

    last = inventory.sample(outer, applications, measure_charge)
    inventory.verify()
    findings.extend(inventory.findings)
    rows.update(inventory.rows)
    for group in profile.groups if profile is not None else ():
        unit = group.unit
        observed = batch_groups[unit]
        group_errors = list(observed.findings)
        if not group_errors:
            final = _slice_path(group, (slices or {}).get(unit), root, group_errors)
            if final != proofs[unit]:
                group_errors.append(f"{unit}: batch ControlGroup was replaced or changed during inventory")
        if observed.control_group is not None:
            group_path = cgroup_path(root, observed.control_group)
            if group_path not in inventory.children:
                group_errors.append(f"{unit}: batch slice ControlGroup was not traversed")
            group_errors.extend(detail for path, detail in ownership_conflicts.items()
                                if path == group_path or group_path in path.parents)
            for child, row in inventory.rows.items():
                if child == observed.control_group or child.startswith(observed.control_group + "/"):
                    group_errors.append(f"{unit}: {child}: {row.reason}")
        if group_errors:
            batch_groups[unit] = BatchObservation(
                observed.declared_mib, None, observed.control_group, observed.members, group_errors,
            )
            findings.extend(group_errors)
    return Snapshot(
        datetime.now(timezone.utc).isoformat(), rows, paths, list(dict.fromkeys(findings)),
        admission_findings, aliases, profile, batch_groups=batch_groups,
        admission_cuts=tuple(cut for cut in (first, last) if cut is not None),
        release_caps=cap_verdicts, self_capped=self_capped,
    )


def capture(
    spec: ObservationSpec, pauses: dict[str, WorkloadPause], root: Path = CGROUP_ROOT, *,
    profile: BatchProfile | None = None,
) -> Snapshot:
    expected = {unit for unit, (category, _) in _declared_classes(spec).items()
                if category in _MANDATORY_CLASSES}
    expected.update(unit for unit in pauses if unit.endswith(".service"))
    ports: set[int] = listener_ports() if any(pause.port is not None for pause in pauses.values()) else set()
    if profile is None:
        return reconcile(spec, live_services(expected), pauses, root, ports, unit_state=_unit_state,
                         refresh=reread_service)
    services, probes = _live_services(expected, profile)
    return reconcile(spec, services, pauses, root, ports, profile=profile,
                     slices=_live_slices(profile), template_probes=probes, unit_state=_unit_state,
                     refresh=reread_service)
