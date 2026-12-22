#!/usr/bin/env python3
"""Enforce the dashboard box's aggregate memory budget.

The invariant: the sum of every application unit's MemoryMax must fit in RAM
with a reserve left over for the kernel and page cache.

Per-service caps bound ONE runaway process. They do nothing when several
services grow toward their individually-legal ceilings at once -- the kernel
OOM killer then fires against whatever it picks, which need not be the service
that caused the pressure. On 2026-07-27 the sum stood at ~4650 MB against
1913 MB of RAM (2.4x) and the box cascaded into an unmanageable state.

Two modes:

  --declared   Check budget.yaml against itself (no systemd needed). This is
               the CI mode: it catches a service being added to the budget
               that pushes the sum over the ceiling, before it ever ships.

  --installed  Check what systemd has ACTUALLY loaded, and additionally assert
               that every unit in budget.yaml is installed with the values the
               budget declares. This is the on-box mode, run by box_health.sh.
               It catches drift -- a hand-edited drop-in, a unit whose limits
               were never installed, or a service running with no cap at all.

STEADY STATE IS MEASURED, NEVER DECLARED
----------------------------------------
`max_steady_state_fraction` is the bound that governs normal operation. Until
2026-07-29 it was computed by summing a hand-maintained `observed_mb:` per
service in budget.yaml -- a fixed number describing a continuously-moving
quantity. It went wrong the only way it could: three separate hand
re-measurements (litellm-proxy, metron-api/config-I5216,
dashboard/config-I5237), and on the day the check that compares them to the box
first ran, three of fourteen units disagreed with their declaration, one by
2.8x. Each round produced a true, unactionable finding whose only remedy was
editing the number back.

A declared value the live system can measure is not a declaration, it is a
cache -- and an uninvalidated cache generates a permanent stream of correct
alerts about itself. `observed_mb` is therefore GONE. In --installed mode the
steady-state sum is read from each unit's `memory.current`. budget.yaml now
declares only the BOUND (`max_steady_state_fraction`), which is a policy
decision a human legitimately owns.

Consequence, stated rather than hidden: the steady-state bound cannot be
evaluated off-box, so --declared no longer checks it. That is honest -- the CI
version of this bound was only ever as good as numbers nobody could verify --
and the loss is covered by box_health.sh running --installed every 10 minutes.

SEVERITY IS A PROPERTY OF THE INVARIANT, NOT OF THIS CHECK
----------------------------------------------------------
Two findings that are not the same event must not exit the same way. A box over
its memory budget is a page; a censored reading or an unowned drop-in is
bookkeeping about how well we can see the box. Emitting both at one severity
makes the page rate track hygiene rather than health, which is how a class gets
tuned out. Hence:

  0  every invariant holds and nothing impairs the reading
  1  INVARIANT BREACH -- caps over the declared overcommit, steady state over
     its limit, RAM drift, a cap that does not match the budget, a service with
     no cap or no reclaim window. Pages.
  2  OBSERVATION HYGIENE ONLY -- every invariant above holds; something is
     degrading the measurement (censored reading, unmeasurable unit, orphan
     drop-in). Recorded, does not page.
  3  the check could not run at all (watchdog malfunction).

Policy: nous-ergon-ops/policies/shared-application-host-policy.md T1-1;
severity tiering per overseer-policy.md invariant 17.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import pathlib
import subprocess
import sys
from contextvars import ContextVar
from dataclasses import asdict
from collections.abc import Mapping
from typing import NamedTuple, TypedDict, cast

if __name__ == "__main__" and not __package__:
    from batch_memory import BATCH_PROFILE, MIB, BatchProfile, load_batch_profile
    from systemd_memory import (
        CGROUP_ROOT, BatchObservation, BudgetedUnit, MemoryBudget, ObservationSpec,
        CapVerdict, Snapshot, capture, cgroup_path, live_release_oneshots, release_capped_caps,
        service_names,
    )
    from workload_pauses import (
        WorkloadPause, load_workload_pauses,
    )
else:
    from infrastructure.batch_memory import BATCH_PROFILE, MIB, BatchProfile, load_batch_profile
    from infrastructure.systemd_memory import (
        CGROUP_ROOT, BatchObservation, BudgetedUnit, MemoryBudget, ObservationSpec,
        CapVerdict, Snapshot, capture, cgroup_path, live_release_oneshots, release_capped_caps,
        service_names,
    )
    from infrastructure.workload_pauses import (
        WorkloadPause, load_workload_pauses,
    )

try:
    import yaml
except ImportError:  # pragma: no cover - surfaced loudly, never swallowed
    print("check_memory_budget: PyYAML not available", file=sys.stderr)
    sys.exit(3)  # cannot run -- a watchdog malfunction, not a budget verdict

MEMINFO = pathlib.Path("/proc/meminfo")
BUDGET = pathlib.Path(__file__).parent / "systemd" / "resource-limits" / "budget.yaml"

# Module constants rather than literals inside the readers, so tests can point
# them at a fixture tree. A check that can only be exercised on the live box is
# a check that never gets exercised.
_CGROUP_ROOT = CGROUP_ROOT
_CGROUP_PATHS: ContextVar[dict[str, pathlib.Path] | None] = ContextVar("memory paths", default=None)

_SUFFIX = {"K": 1024, "M": 1024**2, "G": 1024**3}

# ── The console surface (alpha-engine-config-I5863) ────────────────────────
#
# observability-policy.md §3.3 requires headroom as a signal in its own right:
# "memory and disk against their caps, and cgroup throttling where a cap exists.
# A service pinned at 96% of its memory cap is a finding; a service using 400MB
# is a number." §8.1 requires it RENDERED, and until this existed none of it
# reached a console surface -- it travelled as a Telegram page and a journal
# line, plus box_health.sh's health_problems gauge (a journal line since
# 2026-10-09, alpha-engine-config-I11792), which is deliberately a bare
# count and cannot name a unit.
#
# This does NOT re-implement any detection. Every input below is already
# computed by this file or by box_health.sh; --emit-check renders their verdict
# onto the console surface. observability-policy.md §8.2: "a new CONSUMER
# renders the existing planes' verdicts; it never re-implements a fifth monitor
# asking a question one of the four already answers."
CHECK_ID = "box_memory_headroom"
CHECK_LABEL = "Dashboard box memory headroom (per-service caps + throttling)"
# box-health.timer fires every 10 minutes and this publishes once per run. The
# console derives staleness from this, so it has to be the REAL cadence: too
# high and a dead check reads healthy for longer than it should.
CHECK_CADENCE_MINUTES = 10

# The counters box_health.sh recorded at the END of its previous run. Reading
# the same file rather than keeping a second one is the point -- the delta this
# check reports and the delta box_health.sh alerts on are then the same number
# by construction, not by two implementations agreeing.
#
# $STATE_DIRECTORY is exported by systemd from box-health.service's
# StateDirectory=; the literal fallback is for running this by hand.
_THROTTLE_STATE = pathlib.Path(
    os.environ.get("STATE_DIRECTORY", "/var/lib/box-health")
) / "cgroup-high-counts"

# Matches box_health.sh's CGROUP_HIGH_DELTA_MIN. A handful of reclaim events
# during a deploy restart is normal and self-corrects; the at-rest rate on this
# box is zero, so 10 inside one tick is unambiguously a burst.
THROTTLE_DELTA_MIN = 10


class _HeadroomDetails(TypedDict, total=False):
    used_fraction: float
    provenance: str
    reason: str


class HeadroomRow(_HeadroomDetails):
    unit: str
    current_mb: int | None
    working_set_mb: int | None
    high_mb: int | None
    max_mb: int | None
    peak_mb: int | None
    throttle_delta: int | None
    censored: bool
    state: str


def parse_bytes(value: str) -> int:
    """Parse a systemd size string (250M, 1G, 1048576) into bytes."""
    value = str(value).strip()
    if value in ("infinity", ""):
        # An uncapped service is the thing this check exists to catch. Treat it
        # as infinite so it can never silently pass the sum.
        return sys.maxsize
    if value[-1].upper() in _SUFFIX:
        return int(float(value[:-1]) * _SUFFIX[value[-1].upper()])
    return int(value)


def systemd_show(unit: str, prop: str) -> str:
    r = subprocess.run(
        ["systemctl", "show", unit, "-p", prop, "--value"],
        capture_output=True, text=True,
    )
    if r.returncode != 0:
        raise RuntimeError(f"systemctl show {unit} {prop} failed: {r.stderr.strip()}")
    return r.stdout.strip()


def cgroup_directory(unit: str) -> pathlib.Path:
    """Use the reconciled unit paths for every live read in this invocation."""
    paths = _CGROUP_PATHS.get()
    if paths is not None:
        return paths[unit]
    return cgroup_path(_CGROUP_ROOT, systemd_show(unit, "ControlGroup"))


def cgroup_value(unit: str, filename: str) -> int | None:
    """Read one integer from a unit's cgroup v2 file. None if unreadable.

    None is a legitimate answer -- a unit that is not running has no cgroup --
    and is handled explicitly at every call site rather than defaulted to a
    number, which would make a missing reading look like a passing one.
    """
    try:
        raw = (cgroup_directory(unit) / filename).read_text().strip()
    except (OSError, RuntimeError, KeyError, ValueError):
        return None
    if raw == "max":
        return sys.maxsize
    try:
        return int(raw)
    except ValueError:
        return None


def cgroup_stat(unit: str, key: str) -> int | None:
    """One key out of a unit's `memory.stat`. None if unreadable or absent.

    Separate from `cgroup_value()` for the same reason `memory_events_high()`
    is: `memory.stat` is a key/value table, not a bare integer. None rather
    than 0 on failure — a key that cannot be read has not been shown to be
    zero, and a zero here would make a service look like pure page cache.
    """
    try:
        raw = (cgroup_directory(unit) / "memory.stat").read_text()
    except (OSError, RuntimeError, KeyError, ValueError):
        return None
    for line in raw.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0] == key:
            try:
                return int(parts[1])
            except ValueError:
                return None
    return None


def non_reclaimable_bytes(unit: str) -> int | None:
    """The part of a unit's charge that a cap cannot reclaim: anon + swapped-out.

    `memory.current`, `memory.peak` and the caps themselves all count anonymous
    memory AND reclaimable page cache. For sizing a cap that is the right
    quantity — the kernel enforces on the same total. For deciding whether a
    reading has been CENSORED it is the wrong one, because page cache pinned at
    `memory.high` is not suppressed demand: it is a cache that grew until the
    cap reclaimed it, which is the cap working, at the cost of some reclaim.

    Swap is included because a swapped-out page is working set that was pushed
    out, not memory the service stopped needing. This box runs with 1 GB of
    swap and ~310 MB of it in use.

    None when `memory.stat` cannot be read, and every caller treats that as
    "unknown" rather than as a small number — an unreadable table must never
    downgrade a finding.
    """
    anon = cgroup_stat(unit, "anon")
    if anon is None:
        return None
    swap = cgroup_value(unit, "memory.swap.current")
    if swap is None or swap == sys.maxsize or swap < 0 or anon < 0:
        return None
    return anon + swap


def warn_fraction_of(spec: Mapping[str, object]) -> float:
    """budget.yaml's `headroom_warn_fraction`, read in one place.

    Two call sites need it — the console rows and the censored-reading
    qualifier — and a literal default repeated at each is the same defect this
    file removed when it deleted `observed_mb`: a declared value copied into
    code, free to diverge from the declaration silently.
    """
    return float(cast("float | str", spec.get("headroom_warn_fraction", 0.90)))


def censored_observation(unit: str, warn_fraction: float) -> str | None:
    """Detect a live reading that is a FLOOR rather than a measurement.

    `memory.peak >= memory.high` means the cgroup has been held at its soft cap
    since it last started. Everything measured in that state is bounded by the
    cap itself, so `memory.current` is the largest value the ceiling permitted --
    not the service's working set.

    This tell has been found BY HAND three times on this box (litellm-proxy,
    metron-api/config-I5216, dashboard/config-I5237) and written into a prose
    `note:` each time instead of a check. Each time, the cap was then raised to
    just above the censored floor and the service re-pinned within a day,
    because the floor was never the working set. config-I5237 raised
    dashboard.service 210M -> 260M and it was throttling again the next day.

    It survived the removal of `observed_mb` -- and matters MORE without it --
    because the steady-state sum is now read straight from these cgroups. A
    censored unit makes that sum read safer than it is, so the bound is reported
    as a floor rather than as a pass. That is the difference between an unproven
    invariant and a satisfied one, and this is the only thing that can tell them
    apart.

    `peak >= high` IS NOT SUFFICIENT ON ITS OWN (2026-08-03). `memory.peak` is
    a high-water mark that never decays short of a restart, so a service that
    grazed its soft cap ONCE reads CENSORED for the rest of its uptime even if
    it has sat comfortably below the cap ever since. Measured: metron-api.service
    read `peak 280 == high 280` after three days up, so it was reported censored
    on every tick -- but with its cap temporarily raised 280M -> 480M it did not
    move at all across thirteen minutes (current flat at 214 MiB, peak flat at
    280, zero new MemoryHigh events, `some avg10=0.00`). Its working set is
    ~214 MiB. Nothing was suppressed; the reading was never a floor.

    That false positive is not free even at hygiene severity: it names a service
    whose only correct action is "do nothing", and its own remedy text says
    "raise the cap" -- against a box with 1.26x of a 1.27x overcommit bound
    already spent. A finding that recommends spending scarce headroom on a
    non-problem is worse than silence.

    So the verdict now requires the pin to be CURRENT, not merely historical:
    the service must also be sitting at or above `headroom_warn_fraction` of its
    soft cap right now. Checked against every real instance this check exists
    for -- vires 115/112 (103%), dashboard 335/340 (98.5%), metron-api at the
    time of config-I5216 384/385 (99.7%) -- all still fire. metron-api today,
    at 214/280 (76%), does not.

    A PIN MADE OF PAGE CACHE IS NOT A CENSORED READING EITHER (2026-08-16).
    `memory.current` counts anonymous memory AND reclaimable page cache, so a
    service that reads files steadily fills the gap between its working set and
    its soft cap with cache and then sits at the cap indefinitely. Measured on
    dashboard.service the day this was added: current 411 MiB against a 420 MiB
    soft cap -- 98%, peak 421, verdict CENSORED -- of which anon was 183 MiB and
    page cache 224 MiB. Its working set was 44% of the cap it was reported as
    pinned against, and it was the ONLY budgeted unit on the box where cache
    dominated; every other one was >= 90% anon.

    The cost of getting this wrong is not noise, it is the remedy. This
    function's own text says "raise the cap"; a fourth raise for this unit
    would have spent scarce overcommit headroom on a cache that grows straight
    back into it, and budget.yaml's note had already escalated the next raise
    to a right-sizing DECISION -- a human ruling requested on a quantity that
    was never the working set.

    So the pin must be made of memory the cap cannot reclaim. When
    `memory.stat` is unreadable the working set is UNKNOWN and the finding
    stands: an absent table never downgrades a verdict.
    """
    peak = cgroup_value(unit, "memory.peak")
    high = cgroup_value(unit, "memory.high")
    current = cgroup_value(unit, "memory.current")
    if peak is None or high is None or high == sys.maxsize:
        return None
    if peak < high:
        return None
    # Historical touch without a current pin: the high-water mark is real, the
    # censorship is not. Silent rather than reported -- box_health.sh's throttle
    # delta and the memory-pressure check both fire on a service that IS being
    # held down, so this case is covered by signals that key on the present.
    if current is not None and current < warn_fraction * high:
        return None
    # The pin is current but reclaimable: what holds the cgroup at its cap is
    # page cache, not demand. Silent here -- the console row still renders the
    # unit as `tight` with the anon/cache split in its detail, and the
    # throttle-delta check still owns the cost of the reclaim.
    working_set = non_reclaimable_bytes(unit)
    if working_set is not None and working_set < warn_fraction * high:
        return None
    return (
        f"{unit}: CENSORED reading -- memory.peak ({peak // 1024**2} MiB) has "
        f"reached memory.high ({high // 1024**2} MiB), so this service has been "
        f"pinned at its soft cap since it last started. Its memory.current is a "
        f"FLOOR, not a working set, and the steady-state sum below understates "
        f"by an unknown amount. Raise the cap clear of the service and let it "
        f"run un-pinned -- do NOT re-cap to just above the pinned number."
    )


#: How close to `memory.high` a peak may come before `approaching_the_cap`
#: reports it. Below the pin, deliberately: the whole point is to fire while
#: the reading is still uncensored.
APPROACHING_FRACTION = 0.90


def approaching_the_cap(unit: str, warn_fraction: float) -> str | None:
    """A unit about to censor itself, reported while the fix is still free.

    `censored_observation` above fires once `peak >= high`, which is one MiB
    too late to be cheap. After a unit pins, its `memory.current` is a floor
    and its true demand is unknown, so the raise that buys the reading back has
    to be sized at some multiple of a number nobody trusts — and that multiple
    is guesswork, which is how `nousergon-console` was raised 80M -> 160M at
    "~2x the censored floor" and re-pinned inside a day.

    Before it pins, none of that applies. The reading is real, the raise can be
    sized to it, and it costs NOTHING against the box's overcommit bound
    because only `memory_high` has to move — `memory_max`, which is what
    `sum(memory_max) <= ceiling * overcommit` actually bounds, stays put. The
    same fix goes from free to expensive at the moment this check would have
    fired.

    Measured 2026-08-12: `crucible-dash-api.service` at peak 244 MiB against a
    245M soft cap — 99.6%, and nothing reported it. Both of the box's censored
    units that day (`nousergon-console`, `dashboard.service`) had crossed this
    line on the way in, twice each, unobserved.

    Carries the SAME current-pin requirement as `censored_observation`, for the
    same reason: `memory.peak` is a high-water mark that never decays short of
    a restart, so a service that grazed 90% once would otherwise report for the
    rest of its uptime. `metron-api` at 214/280 (76% current) is the standing
    counter-example and stays silent here too.

    Carries the working-set qualifier too, and for a sharper reason: this
    check's remedy is "raise `memory_high` now, while it is still free". A unit
    whose approach to the cap is page cache would be handed a raise it does not
    need and cannot be sized from, at exactly the moment the advice reads as
    cheap.
    """
    peak = cgroup_value(unit, "memory.peak")
    high = cgroup_value(unit, "memory.high")
    current = cgroup_value(unit, "memory.current")
    if peak is None or high is None or high == sys.maxsize:
        return None
    # At or past the cap is `censored_observation`'s finding, not this one —
    # one condition, one voice.
    if peak >= high or peak < APPROACHING_FRACTION * high:
        return None
    if current is not None and current < warn_fraction * high:
        return None
    working_set = non_reclaimable_bytes(unit)
    if working_set is not None and working_set < warn_fraction * high:
        return None
    return (
        f"{unit}: APPROACHING its soft cap -- memory.peak ({peak // 1024**2} "
        f"MiB) is at {100 * peak / high:.0f}% of memory.high "
        f"({high // 1024**2} MiB) and the service is sitting there now. Raise "
        f"memory_high in budget.yaml WHILE THE READING IS STILL UNCENSORED: "
        f"memory_max does not need to move, so it costs nothing against the "
        f"overcommit bound, and the new cap can be sized to a real working set "
        f"instead of to a floor. After it pins, neither is true."
    )


#: A cap this many times its own observed peak is reported as over-provisioned.
#: 2.5x, not something tighter: `memory_max` is a spike ceiling, not a fit, and
#: the units here legitimately burst (AWS CLI subprocesses, ONNX model loads,
#: large dataframe renders). The point is to catch a cap that is 4-6x its
#: demand, not to shave a well-sized one.
OVER_PROVISION_RATIO = 2.5

#: A unit must have been up this long before its peak is allowed to argue for
#: a LOWER cap. This is the whole safety of the check — see the docstring.
OVER_PROVISION_MIN_UPTIME_DAYS = 7


def over_provisioned(unit: str, uptime_days: float | None) -> str | None:
    """A cap far above its own long-observed peak, reported so it can be given back.

    THE ASYMMETRY THIS FIXES. Every other memory check on this box reports
    PRESSURE: throttling, censored readings, a peak approaching its cap. None
    of them has ever reported SLACK, so caps here have only ever moved in one
    direction. Twenty-two commits have touched budget.yaml and every single one
    that changed a number RAISED it — 80->160, 112->160->380, 210->260->340->420,
    245->300. Nothing has ever given memory back, not because nothing could,
    but because nothing ever said so.

    What that produced, measured 2026-08-12: `sum(memory_max)` = 4324 MB against
    a 4373 MB bound, so the budget reads FULL — while the sum of every unit's
    real observed peak is 2254 MB, **69% of the 3263 MB ceiling**. The caps are
    1.92x the demand. The box was one raise away from being resized to buy
    headroom it already had.

    WHY THE MINIMUM UPTIME IS THE ENTIRE SAFETY OF THIS CHECK. A low peak does
    not mean a small working set — it can mean the expensive path has not run
    yet. `vires.service` is the standing proof: peak 87 MiB against a 460 MiB
    cap, which reads as 373 MB of free slack, and is not. Its vector leg
    lazy-loads FastEmbed / bge-small-en-v1.5 on the FIRST exercise search,
    +213 MiB marginal, ~316 MiB resident. Nobody had searched since its restart.
    Trimming on that reading reproduces the 2026-08-03 wedge exactly.

    Seven days is long enough that a daily or weekly path has run at least once.
    It is NOT long enough to prove a monthly one has, which is why this reports
    and never applies: the output is a proposal for a human or a PR to weigh
    against the unit's own budget.yaml note, where the un-exercised paths are
    documented. `llm-egress-proxy` is the case in point — 127 MiB peak over 16
    days against a 400 MiB cap, and its note says DO NOT LOWER because startup
    shells out to the AWS CLI five times. The 16-day peak INCLUDES that startup,
    so the note is arguably contradicted by measurement — and that argument
    belongs in a PR with a human reading it, not in an automatic trim of the
    DLP egress path.
    """
    peak = cgroup_value(unit, "memory.peak")
    hard = cgroup_value(unit, "memory.max")
    if peak is None or hard is None or hard == sys.maxsize or peak == 0:
        return None
    if uptime_days is None or uptime_days < OVER_PROVISION_MIN_UPTIME_DAYS:
        return None
    if hard < OVER_PROVISION_RATIO * peak:
        return None
    suggested = max(64, int((2 * peak) / 1024**2))
    return (
        f"{unit}: OVER-PROVISIONED -- memory.max ({hard // 1024**2} MiB) is "
        f"{hard / peak:.1f}x its peak ({peak // 1024**2} MiB) over "
        f"{uptime_days:.0f} days up. Roughly {(hard - peak) // 1024**2} MiB is "
        f"reserved against a spike that has not happened. sum(memory_max) is "
        f"what the overcommit bound limits, so this is headroom the box cannot "
        f"spend on a unit that needs it. Consider memory_max ~{suggested}M "
        f"(2x peak) -- but READ THIS UNIT'S budget.yaml NOTE FIRST: a low peak "
        f"can mean an expensive path has not run, not that it is cheap."
    )


# ── Rolling peak MARKS (alpha-engine-config-I7294) ─────────────────────────
#
# `memory.peak` is a cgroup counter that RESETS WHEN THE UNIT RESTARTS, and
# deploy-on-merge.sh restarts services on merge. Every check on this box that
# needs a trustworthy observation window therefore loses its evidence on the
# cadence the box ships code — measured 2026-08-14, immediately after the #682
# deploy: 13 of 15 units were under the 7-day minimum, and the only two that
# were not are the two nothing had deployed in seventeen days.
#
# The units that change most often are exactly the ones whose peak never
# survives long enough to be believed, which is backwards. Three separate
# tracked items were stuck behind the same missing thing: the cap-proposal loop
# (I7291) had almost nothing eligible to size, `dashboard.service` had never
# been measured over 72h because deploys kept landing inside the window
# (I6287), and the AWS agents had never had a normal-day reading recorded at
# all (I5276).
#
# So the high-water mark is kept HERE, in box-health's own state directory,
# across restarts. It resets on exactly one event: the unit's declared cap
# changing. That is deliberate — a new cap is a new experiment, and carrying a
# mark measured under the old ceiling into the new one would report a bound
# the unit was never free to exceed as though it were demand.
#
# WHAT THE MARK MEASURES, STATED HONESTLY. `memory.peak` counts anonymous
# memory AND reclaimable page cache. That overstates demand — but it is also
# exactly what `memory.high`/`memory.max` count, so a cap sized from this mark
# and the cap's own enforcement agree by construction. Where the two would
# disagree is a cgroup hosting foreign work: `amazon-ssm-agent.service` reads
# 518 MB current / 1689 MB peak while its own processes hold 34 MB of anon,
# because every SSM-delivered command — including the deploy build — runs
# inside it, and 421 MB of that current is page cache. That is why the agents
# are OBSERVED and not capped; see budget.yaml's `observe_only:` block.
_PEAK_MARKS = pathlib.Path(
    os.environ.get("STATE_DIRECTORY", "/var/lib/box-health")
) / "peak-marks.json"


def read_peak_marks(path: pathlib.Path | None = None) -> dict[str, dict]:
    """The stored marks, or {} if there are none yet.

    Empty is legitimate (first run after a deploy that added this) and every
    caller falls back to the live cgroup reading rather than treating a missing
    mark as a zero — same rule as `throttle_baseline` above.
    """
    try:
        raw = (path or _PEAK_MARKS).read_text()
    except OSError:
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        # A truncated write is a broken observation, not a fresh start: say so
        # by discarding it, and let the caller's hygiene line report it.
        return {}
    return data if isinstance(data, dict) else {}


def update_peak_marks(
    units: list[tuple[str, int | None]],
    *,
    now: "_dt.datetime | None" = None,
    path: pathlib.Path | None = None,
) -> dict[str, dict]:
    """Fold this tick's live peaks into the stored marks and persist them.

    `units` is (unit, declared_max_mb) — None for an observe-only unit, which
    has no declared cap and therefore never resets on one.
    """
    marks = read_peak_marks(path)
    stamp = (now or _dt.datetime.now(_dt.timezone.utc)).replace(microsecond=0).isoformat()
    for unit, declared_max_mb in units:
        live = cgroup_value(unit, "memory.peak")
        if live is None or live == sys.maxsize:
            continue
        live_mb = live // 1024**2
        # The WORKING-SET high-water mark, tracked alongside the peak because
        # the two answer different questions and only one of them survives a
        # cache-dominated cgroup. `memory.peak` has no working-set counterpart
        # in cgroup v2, so this is a sampled maximum: it can only miss a spike
        # between ticks, never invent one, and box_health.sh ticks every 10
        # minutes. Sampled-low is the safe direction for a number that argues
        # for a LOWER cap only after a 7-day window.
        live_ws = non_reclaimable_bytes(unit)
        live_ws_mb = None if live_ws is None else live_ws // 1024**2
        prev = marks.get(unit)
        if prev is None or prev.get("cap_mb") != declared_max_mb:
            marks[unit] = {"peak_mb": live_mb, "window_start": stamp,
                           "cap_mb": declared_max_mb}
            if live_ws_mb is not None:
                marks[unit]["ws_peak_mb"] = live_ws_mb
            continue
        merged = {
            "peak_mb": max(int(prev.get("peak_mb", 0)), live_mb),
            "window_start": prev.get("window_start", stamp),
            "cap_mb": declared_max_mb,
        }
        prev_ws = prev.get("ws_peak_mb")
        if live_ws_mb is not None or prev_ws is not None:
            merged["ws_peak_mb"] = max(
                int(prev_ws or 0), int(live_ws_mb or 0)
            )
        marks[unit] = merged
    target = path or _PEAK_MARKS
    # Atomic: box_health.sh's tick and a manual run can overlap, and a
    # half-written marks file would silently reset every window on the box.
    tmp = target.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(marks, indent=2, sort_keys=True))
    tmp.replace(target)
    return marks


def _anon_mb(unit: str) -> int | None:
    """Anonymous memory from `memory.stat`, in MB, or None.

    Reported alongside `memory.current` for observe-only units because the two
    differ by an order of magnitude there and only one of them is demand:
    `amazon-ssm-agent` read 518 MB current against 34 MB anon on 2026-08-14,
    the remaining 421 MB being reclaimable page cache. A disposition argued
    from `memory.current` on a cgroup like that is arguing from the cache.
    """
    anon = cgroup_stat(unit, "anon")
    return None if anon is None else anon // MIB


def mark_window_days(mark: dict, now: "_dt.datetime | None" = None) -> float | None:
    """Days of observation behind a mark, or None if it carries no start."""
    start = mark.get("window_start")
    if not start:
        return None
    try:
        began = _dt.datetime.fromisoformat(start)
    except ValueError:
        return None
    if began.tzinfo is None:
        began = began.replace(tzinfo=_dt.timezone.utc)
    ref = now or _dt.datetime.now(_dt.timezone.utc)
    return max(0.0, (ref - began).total_seconds() / 86400)


# ── Cap PROPOSALS (alpha-engine-config-I7291) ──────────────────────────────
#
# WHAT THIS ADDS THAT THE CHECKS ABOVE DO NOT.
#
# Every check above this line detects and stops. `censored_observation` says a
# cap is too tight, `approaching_the_cap` says one is about to be, and
# `over_provisioned` says one is too loose — and the ACT step for all three is
# a human editing a number in budget.yaml. Twenty-three commits have done
# exactly that, six of them in the eleven days to 2026-08-13. A `memory_high:`
# is therefore a hand-maintained point estimate of a continuously-moving
# quantity, which is precisely the defect this file's own header records for
# the `observed_mb:` field it deleted in July — relocated one level up rather
# than removed.
#
# This block closes the loop: it DERIVES the number from the same measurement
# the checks already read, and emits it as machine-readable JSON that
# `apply_cap_proposals.py` turns into a pull request. The human keeps the
# merge. Nothing here ever writes budget.yaml, restarts a unit, or touches the
# box — a proposal is a diff with a measurement attached, not an action.
#
# WHY THESE MULTIPLES. `memory_max` at 2.4x the measured peak is the band
# #662 landed on when it lowered the box's first two caps ever (nginx 2.3x,
# llm-egress-proxy 2.4x), argued there against sixteen days of startup-
# inclusive peak. `memory_high` at 70% of max is budget.yaml's stated
# reclaim-window convention.
#
# The two are chosen so a freshly proposed cap does not immediately trip the
# checks above — 2.4x < OVER_PROVISION_RATIO (2.5x), and the APPROACHING line
# sits at 0.9 * 1.68x peak = 1.51x peak, well clear. A proposal that would
# instantly re-report is not a proposal, it is a loop, and
# `test_cap_proposals.py` asserts the arithmetic rather than trusting this
# paragraph.
PROPOSAL_MAX_MULTIPLE = 2.4
PROPOSAL_HIGH_FRACTION = 0.70
#: Same seven days `over_provisioned` requires, and for the identical reason:
#: a peak is only as good as the window behind it, and a unit restarted an hour
#: ago has not run its weekly path. Imported from that constant rather than
#: repeated, so the two can never drift into disagreeing about what "long
#: enough to trust" means.
PROPOSAL_MIN_UPTIME_DAYS = OVER_PROVISION_MIN_UPTIME_DAYS
#: Below this much disagreement, the declared cap is left alone. Without it,
#: every weekly run opens a PR shaving 4 MB off something — churn that trains
#: the reader to merge these without reading, which is the one failure mode a
#: proposal loop must not have.
PROPOSAL_TOLERANCE = 0.15
#: No proposal ever goes below this, whatever the peak says. A 20 MB cap on a
#: Python service is arithmetically derivable and operationally absurd.
PROPOSAL_MIN_MAX_MB = 64
PROPOSAL_ROUND_MB = 10

#: Per-unit opt-out key in budget.yaml: `cap_proposals: manual`. For a unit
#: whose correct cap is an argument rather than a measurement.
PROPOSAL_OPT_OUT = "manual"


def _round_up_mb(value_mb: float) -> int:
    """Round up to the next PROPOSAL_ROUND_MB, so proposals are readable numbers."""
    return int(PROPOSAL_ROUND_MB * -(-value_mb // PROPOSAL_ROUND_MB))


def _round_down_mb(value_mb: float) -> int:
    return int(PROPOSAL_ROUND_MB * (value_mb // PROPOSAL_ROUND_MB))


def derive_caps(peak_bytes: int) -> tuple[int, int]:
    """(memory_high, memory_max) in MB, derived from one measured peak.

    Pure arithmetic, deliberately: this is the one function whose output
    becomes a diff against budget.yaml, so it must be exercisable without a
    cgroup, a box, or a systemd.

    `memory_max` rounds DOWN to the readable step and `memory_high` rounds UP,
    which is not cosmetic. At a 10 MB step and a small peak, rounding the hard
    cap up carries it past 2.5x — so a proposal derived at 2.4x would be
    reported as over-provisioned by the very next tick of the check above it.
    Rounding the two ends outward-from-the-peak keeps every derived pair inside
    the band both checks agree on, at every peak size.
    """
    peak_mb = peak_bytes / 1024**2
    max_mb = max(PROPOSAL_MIN_MAX_MB, _round_down_mb(peak_mb * PROPOSAL_MAX_MULTIPLE))
    high_mb = _round_up_mb(max_mb * PROPOSAL_HIGH_FRACTION)
    # The reclaim window is the point of having two numbers; a rounding
    # collision that erased it would ship a unit that goes from unconstrained
    # straight to a kill.
    if high_mb >= max_mb:
        high_mb = max_mb - PROPOSAL_ROUND_MB
    return high_mb, max_mb


def propose_for_unit(
    svc: BudgetedUnit,
    *,
    peak: int | None,
    high: int | None,
    hard: int | None,
    uptime_days: float | None,
    mark: dict | None = None,
    now: "_dt.datetime | None" = None,
    working_set: int | None = None,
    warn_fraction: float = 0.90,
) -> dict:
    """One unit's proposal record, or the reason there isn't one.

    Every outcome is RECORDED, including the holds. A proposal loop that
    silently omits the units it could not size reports "3 proposals" over a box
    where twelve units went unexamined, and reads as coverage it does not have
    (observability-policy.md §8.3 — UNREPORTED must never collapse into
    HEALTHY).
    """
    unit = svc["unit"]
    declared_high = parse_bytes(svc["memory_high"]) // 1024**2
    declared_max = parse_bytes(svc["memory_max"]) // 1024**2

    # The ROLLING mark is the evidence when there is one, and the live cgroup
    # reading only when there is not (I7294). A mark whose cap_mb no longer
    # matches what budget.yaml declares was reset by the writer on the tick the
    # cap changed, so a stale ceiling can never be read as demand here — but
    # assert it rather than trust the writer, because the two run in different
    # processes and the failure is silent.
    window_days = uptime_days
    observed = peak
    source = "live memory.peak"
    if mark and mark.get("cap_mb") == declared_max:
        days = mark_window_days(mark, now)
        if days is not None:
            marked = int(mark.get("peak_mb", 0)) * 1024**2
            observed = max(observed or 0, marked) or None
            window_days = days
            source = f"rolling mark since {mark.get('window_start')}"

    rec = {
        "unit": unit,
        "declared_high_mb": declared_high,
        "declared_max_mb": declared_max,
        "peak_mb": None if observed is None else observed // 1024**2,
        "uptime_days": None if window_days is None else round(window_days, 1),
        "observation": source,
    }

    if str(svc.get("cap_proposals", "")).lower() == PROPOSAL_OPT_OUT:
        return {**rec, "status": "hold-manual",
                "detail": "budget.yaml declares cap_proposals: manual for this unit"}
    if peak is None or high is None or hard is None or hard == sys.maxsize:
        return {**rec, "status": "hold-unmeasurable",
                "detail": "no live cgroup reading (unit not running, or uncapped)"}
    if peak >= high:
        # A CACHE-DOMINATED PIN IS SIZEABLE, AND SIZING IT FROM THE PEAK WOULD
        # BE CIRCULAR (config-I7445). When the charge holding a cgroup at its
        # cap is reclaimable page cache, `memory.peak` is a function of the CAP
        # — cache grows into whatever clearance it is given — so 2.4x that peak
        # proposes a ceiling derived from the previous ceiling. dashboard.service
        # measured 2026-08-16: peak 421 MiB of which 183 MiB was working set;
        # sizing from the peak proposes ~1010M against a box with 49 MB of
        # overcommit headroom, while sizing from demand proposes 430M.
        #
        # So this case is only a HOLD while the working set is unknown or is
        # itself against the cap. Where the working set is measured, has a
        # window behind it, and is comfortably clear of the cap, the unit is
        # sized from DEMAND and the cache lives inside the result.
        ws_observed = working_set
        ws_source = "live memory.stat"
        ws_window = uptime_days
        if mark and mark.get("cap_mb") == declared_max and mark.get("ws_peak_mb"):
            days = mark_window_days(mark, now)
            if days is not None:
                ws_observed = max(
                    ws_observed or 0, int(mark["ws_peak_mb"]) * 1024**2
                ) or None
                ws_window = days
                ws_source = f"rolling working-set mark since {mark.get('window_start')}"
        cache_dominated = (
            ws_observed is not None and ws_observed < warn_fraction * high
        )
        if not cache_dominated:
            # The one case that stays human, on purpose. A censored peak is a
            # FLOOR, so sizing a cap from it re-pins on the next growth — the
            # nousergon-console 80M -> 160M -> re-pinned-in-a-day sequence. The
            # remedy is a raise clear of the pin, which is a judgement about how
            # much clearance to buy, not an arithmetic operation on a number
            # nobody trusts.
            return {**rec, "status": "hold-censored",
                    "detail": (f"memory.peak ({peak // 1024**2} MiB) has reached memory.high "
                               f"({high // 1024**2} MiB) — the reading is a floor. Needs a "
                               f"human raise CLEAR of the pin before it can be sized.")}
        if ws_window is None or ws_window < PROPOSAL_MIN_UPTIME_DAYS:
            return {**rec, "status": "hold-young",
                    "detail": (f"pin is page cache (working set "
                               f"{ws_observed // 1024**2} MiB against a "
                               f"{high // 1024**2} MiB soft cap), so it is sizeable from "
                               f"demand — but the working-set window "
                               f"({None if ws_window is None else round(ws_window, 1)}d, "
                               f"{ws_source}) is under the {PROPOSAL_MIN_UPTIME_DAYS}d "
                               f"minimum")}
        want_high, want_max = derive_caps(ws_observed)
        rec = {**rec, "observation": ws_source,
               "working_set_mb": ws_observed // 1024**2}
        moved = (abs(want_max - declared_max) > PROPOSAL_TOLERANCE * declared_max
                 or abs(want_high - declared_high) > PROPOSAL_TOLERANCE * declared_high)
        if not moved:
            return {**rec, "status": "ok",
                    "detail": (f"pinned by page cache, but the declared caps are within "
                               f"{PROPOSAL_TOLERANCE:.0%} of the working-set derivation "
                               f"({want_high}M/{want_max}M)")}
        return {
            **rec,
            "status": "propose",
            "proposed_high_mb": want_high,
            "proposed_max_mb": want_max,
            "direction": "raise" if want_max > declared_max else "lower",
            "detail": (f"pinned at its soft cap by reclaimable page cache, NOT by demand: "
                       f"working set {ws_observed // 1024**2} MiB over "
                       f"{round(ws_window, 1)}d ({ws_source}) against a "
                       f"{high // 1024**2} MiB soft cap. Sized from demand, because "
                       f"memory.peak here is a function of the cap: "
                       f"memory_max = {PROPOSAL_MAX_MULTIPLE}x working set, "
                       f"memory_high = {PROPOSAL_HIGH_FRACTION:.0%} of max. Cache lives "
                       f"inside the result; expect more reclaim, not less memory."),
        }
    if window_days is None or window_days < PROPOSAL_MIN_UPTIME_DAYS:
        return {**rec, "status": "hold-young",
                "detail": (f"observation window {rec['uptime_days']}d ({source}) is under "
                           f"the {PROPOSAL_MIN_UPTIME_DAYS}d minimum — a peak this fresh "
                           f"has not seen the unit's weekly paths (the vires.service case)")}

    want_high, want_max = derive_caps(observed)
    moved = (abs(want_max - declared_max) > PROPOSAL_TOLERANCE * declared_max
             or abs(want_high - declared_high) > PROPOSAL_TOLERANCE * declared_high)
    if not moved:
        return {**rec, "status": "ok",
                "detail": (f"declared caps are within {PROPOSAL_TOLERANCE:.0%} of the "
                           f"measured derivation ({want_high}M/{want_max}M)")}
    return {
        **rec,
        "status": "propose",
        "proposed_high_mb": want_high,
        "proposed_max_mb": want_max,
        "direction": "raise" if want_max > declared_max else "lower",
        "detail": (f"peak {observed // 1024**2} MiB over {rec['uptime_days']}d "
                   f"({source}): memory_max = {PROPOSAL_MAX_MULTIPLE}x peak, "
                   f"memory_high = {PROPOSAL_HIGH_FRACTION:.0%} of max"),
    }


def enforce_overcommit(records: list[dict], bound_mb: int) -> list[dict]:
    """Drop RAISING proposals until the proposed sum fits the overcommit bound.

    THE RATIO IS NEVER SHAVED TO FIT, and this function is where that rule is
    mechanised. budget.yaml's header is explicit: if the bound blocks a
    MEASURED cap, that is a signal to re-derive the ratio — a human decision on
    a policy constant — "not to shave the cap to fit". So a blocked raise is
    reported as blocked, with the shortfall named, and never silently resized
    down to whatever was left over. A proposal loop that quietly fits itself
    inside the bound would make the bound look satisfied while the unit that
    needed the memory still does not have it.

    Lowering proposals are never dropped: they only ever move the sum away from
    the bound.
    """
    def eff(rec: dict, use_proposed: bool) -> int:
        if use_proposed and rec.get("status") == "propose":
            return rec["proposed_max_mb"]
        return rec["declared_max_mb"]

    total = sum(eff(r, True) for r in records)
    if total <= bound_mb:
        return records
    # Largest raise first: dropping the biggest offender recovers the most room
    # per proposal withheld, so the smaller measured raises still land.
    raises = sorted(
        (r for r in records if r.get("status") == "propose" and r["direction"] == "raise"),
        key=lambda r: r["proposed_max_mb"] - r["declared_max_mb"],
        reverse=True,
    )
    for rec in raises:
        if total <= bound_mb:
            break
        total -= rec["proposed_max_mb"] - rec["declared_max_mb"]
        rec["status"] = "blocked-overcommit"
        rec["detail"] = (
            f"measured derivation is {rec['proposed_high_mb']}M/{rec['proposed_max_mb']}M, "
            f"but applying it puts sum(memory_max) over the {bound_mb} MB bound. "
            f"Re-derive max_overcommit_ratio or give memory back elsewhere — do NOT "
            f"shave this cap to fit (budget.yaml header)."
        )
        rec.pop("proposed_high_mb", None)
        rec.pop("proposed_max_mb", None)
    return records


def collect_proposals(spec: MemoryBudget) -> dict[str, object]:
    """The whole box's proposal set, as the JSON `apply_cap_proposals.py` consumes."""
    ram_mb = ram_mb_from_proc()
    ceiling_mb = int(ram_mb * (1 - float(spec["reserve_fraction"])))
    bound_mb = int(ceiling_mb * float(spec["max_overcommit_ratio"]))

    marks = read_peak_marks()
    records = [
        propose_for_unit(
            svc,
            peak=cgroup_value(svc["unit"], "memory.peak"),
            high=cgroup_value(svc["unit"], "memory.high"),
            hard=cgroup_value(svc["unit"], "memory.max"),
            uptime_days=unit_uptime_days(svc["unit"]),
            mark=marks.get(svc["unit"]),
            working_set=non_reclaimable_bytes(svc["unit"]),
            warn_fraction=warn_fraction_of(spec),
        )
        for svc in spec["services"]
    ]
    records = enforce_overcommit(records, bound_mb)

    sum_before = sum(r["declared_max_mb"] for r in records)
    sum_after = sum(
        r["proposed_max_mb"] if r["status"] == "propose" else r["declared_max_mb"]
        for r in records
    )
    # Observe-only units are REPORTED, never proposed against: they carry no
    # declared cap by decision, and the whole point of recording them is that
    # "not mentioned anywhere" was the state I5276 refused to accept. Their
    # numbers land in the same artifact as everything else so a disposition can
    # be revisited against evidence rather than against the July estimate.
    observed_only = []
    for entry in spec.get("observe_only", []) or []:
        unit = entry["unit"]
        mark = marks.get(unit, {})
        live_peak = cgroup_value(unit, "memory.peak")
        observed_only.append({
            "unit": unit,
            "status": "observe-only",
            "peak_mb": None if live_peak is None else live_peak // 1024**2,
            "rolling_peak_mb": mark.get("peak_mb"),
            "window_start": mark.get("window_start"),
            "current_mb": (lambda v: None if v is None else v // 1024**2)(
                cgroup_value(unit, "memory.current")),
            "anon_mb": _anon_mb(unit),
        })

    return {
        "schema_version": 2,
        "observe_only": observed_only,
        "ceiling_mb": ceiling_mb,
        "overcommit_bound_mb": bound_mb,
        "sum_max_before_mb": sum_before,
        "sum_max_after_mb": sum_after,
        "derivation": {
            "max_multiple_of_peak": PROPOSAL_MAX_MULTIPLE,
            "high_fraction_of_max": PROPOSAL_HIGH_FRACTION,
            "min_uptime_days": PROPOSAL_MIN_UPTIME_DAYS,
            "tolerance": PROPOSAL_TOLERANCE,
        },
        "records": records,
    }


def unit_uptime_days(unit: str) -> float | None:
    """Days since the unit last entered active, or None if unavailable.

    Uptime is per-UNIT rather than per-box on purpose. `memory.peak` resets on
    restart, so the observation window backing a peak is the unit's own uptime,
    and a box up 16 days tells you nothing about a service restarted an hour
    ago by a deploy.
    """
    try:
        raw = systemd_show(unit, "ActiveEnterTimestampMonotonic")
    except (RuntimeError, OSError):
        return None
    if not raw or not raw.isdigit() or raw == "0":
        return None
    try:
        with open("/proc/uptime", encoding="utf-8") as fh:
            now_s = float(fh.read().split()[0])
    except (OSError, ValueError, IndexError):
        return None
    return max(0.0, (now_s - int(raw) / 1_000_000) / 86400)


def steady_state_mb(
    units: list[str], warn_fraction: float
) -> tuple[int, list[str], list[str]]:
    """Measure the steady-state total from the cgroups, with its caveats.

    Returns (total_mb, unmeasurable_units, censored_units).

    The two caveat lists are returned rather than folded into the total because
    they change what the total MEANS. A sum missing a unit understates; a sum
    including a censored unit understates by an unknown amount. Reporting
    "1410 MB, within the limit" while either is true would be the same defect
    the declared numbers had -- a bound that reads satisfied because its input
    is wrong in the safe direction.
    """
    total, unmeasurable, censored = 0, [], []
    for unit in units:
        current = cgroup_value(unit, "memory.current")
        if current is None or current == sys.maxsize:
            unmeasurable.append(unit)
            continue
        total += current // 1024**2
        if censored_observation(unit, warn_fraction):
            censored.append(unit)
    return total, unmeasurable, censored


def working_set_total_mb(units: list[str]) -> tuple[int, list[str]]:
    """The same sum over memory the caps cannot reclaim. (total_mb, unknown).

    Reported next to `steady_state_mb`, NOT substituted for it. The two differ
    by the page cache the services hold — 375 MB of the 1795 MB total measured
    2026-08-16 — and `max_steady_state_fraction` was calibrated against the
    inclusive number. Swapping the input under a bound whose constant was
    derived from the other quantity would loosen the invariant by ~10 points of
    RAM as a side effect of a reporting change, which is exactly the move
    `principles.md` §2.2 forbids. Which quantity the bound should key on is a
    policy decision with a real argument on both sides (cache is reclaimable
    and never OOMs; cache is also how the box stays fast), and it is Brian's:
    see the Decision Queue item filed with alpha-engine-config-I7445.

    Units whose `memory.stat` cannot be read are returned as unknown rather
    than skipped, so the subtotal can never read as complete when it is not.
    """
    total, unknown = 0, []
    for unit in units:
        ws = non_reclaimable_bytes(unit)
        if ws is None:
            unknown.append(unit)
            continue
        total += ws // 1024**2
    return total, unknown


def swap_total_mb(units: list[str]) -> int:
    """Swapped-out bytes across `units`, in MB. Unreadable units count as 0.

    Exists only so the printed cache figure can be derived honestly:
    `memory.current` charges anon + cache but NOT swap, so cache is
    `current - (anon + swap) + swap`, i.e. `current - anon`. Subtracting swap
    back out of the working-set total is the same arithmetic expressed against
    the two totals that are actually printed, which keeps the three numbers on
    screen reconcilable by the reader.
    """
    total = 0
    for unit in units:
        swap = cgroup_value(unit, "memory.swap.current")
        if swap is not None and swap != sys.maxsize:
            total += swap // 1024**2
    return total


def memory_events_high(unit: str) -> int | None:
    """The cgroup's lifetime MemoryHigh event count, or None if unreadable.

    Separate from cgroup_value() because memory.events is a key/value table,
    not a bare integer. None rather than 0 on failure: a unit whose counter
    cannot be read has not been shown to be quiet, and rendering that as zero
    is absence-of-signal read as health.
    """
    try:
        raw = (cgroup_directory(unit) / "memory.events").read_text()
    except (OSError, RuntimeError, KeyError, ValueError):
        return None
    for line in raw.splitlines():
        if line.startswith("high "):
            try:
                return int(line.split()[1])
            except (IndexError, ValueError):
                return None
    return None


def throttle_baseline() -> dict[str, int]:
    """Per-unit counters as of the END of box_health.sh's previous run.

    Empty is a legitimate, expected state (first run after a deploy or reboot)
    and every caller treats it as "no comparison available" rather than as a
    zero baseline -- a zero baseline would report the cgroup's LIFETIME total
    as this tick's delta, which is the exact defect box_health.sh's
    classify_throttle_delta was rewritten to remove (config-I5216).
    """
    try:
        raw = _THROTTLE_STATE.read_text()
    except OSError:
        return {}
    out: dict[str, int] = {}
    for line in raw.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].isdigit():
            out[parts[0]] = int(parts[1])
    return out


def _paused_headroom_row(svc: BudgetedUnit, pause: WorkloadPause) -> HeadroomRow:
    return {
        "unit": svc["unit"],
        "current_mb": 0,
        "working_set_mb": 0,
        "high_mb": parse_bytes(svc["memory_high"]) // 1024**2,
        "max_mb": parse_bytes(svc["memory_max"]) // 1024**2,
        "peak_mb": None,
        "throttle_delta": None,
        "censored": False,
        "state": "declared_off",
        "provenance": pause.provenance,
        "reason": pause.reason,
    }


def headroom_rows(
    spec: ObservationSpec, pauses: dict[str, WorkloadPause] | None = None
) -> list[HeadroomRow]:
    """One row per unit in budget.yaml, for the console.

    POPULATION IS budget.yaml, NEVER A LIST MAINTAINED HERE. observability-
    policy.md §2.2: "coverage is derived from this registry and never
    hand-listed. A hand-maintained list drifts silently -- the dashboard box's
    watchdog had drifted to 8 of 14 services and omitted nginx, the sole
    ingress for ten vhosts."

    Every unit yields a row, including one that cannot be measured. A unit
    dropped for being unreadable is a unit that renders as nothing, and nothing
    renders as fine.
    """
    warn_fraction = warn_fraction_of(spec)
    baseline = throttle_baseline()
    rows: list[HeadroomRow] = []

    for svc in spec["services"]:
        unit = svc["unit"]
        if pauses and unit in pauses:
            rows.append(_paused_headroom_row(svc, pauses[unit]))
            continue
        current = cgroup_value(unit, "memory.current")
        high = cgroup_value(unit, "memory.high")
        hard = cgroup_value(unit, "memory.max")
        peak = cgroup_value(unit, "memory.peak")
        working_set = non_reclaimable_bytes(unit)
        events = memory_events_high(unit)
        prev = baseline.get(unit)

        # A counter that went BACKWARDS means the cgroup was recreated (the
        # service restarted) between runs. Not throttling, and not an error --
        # the next run re-baselines. Reported as unknown rather than as a
        # negative or a zero.
        delta: int | None = None
        if events is not None and prev is not None and events >= prev:
            delta = events - prev

        row: HeadroomRow = {
            "unit": unit,
            "current_mb": None if current is None else current // 1024**2,
            "high_mb": None if high in (None, sys.maxsize) else high // 1024**2,
            "max_mb": None if hard in (None, sys.maxsize) else hard // 1024**2,
            "peak_mb": None if peak in (None, sys.maxsize) else peak // 1024**2,
            "throttle_delta": delta,
            "censored": bool(censored_observation(unit, warn_fraction)),
            # The part of `current_mb` a cap cannot reclaim. None when
            # `memory.stat` is unreadable -- rendered as unknown, never as
            # "all of it is working set" and never as zero.
            "working_set_mb": (
                None if working_set is None else working_set // 1024**2
            ),
            "state": "ok",
        }

        if current is None:
            # Distinct from a healthy reading AND from a breach: the unit is not
            # running, or its cgroup is gone. Which of those it is belongs to
            # box_health.sh's service check, which owns that question -- this
            # row says only that headroom is unmeasurable here.
            row["state"] = "unmeasurable"
        elif high is None or high == sys.maxsize:
            # No soft limit at all: no reclaim window before the hard cap. The
            # aggregate check already treats this as a breach; the row has to
            # agree rather than render a comfortable-looking percentage.
            row["state"] = "no_soft_cap"
        else:
            used = current / high
            row["used_fraction"] = round(used, 3)
            if used > 1.0:
                row["state"] = "over_soft_cap"
            elif used >= warn_fraction:
                row["state"] = "tight"
            if row["censored"]:
                # Censored outranks tight: the number the percentage is computed
                # from is a FLOOR, so "88% of cap" is not a measurement. This box
                # has been wrong about dashboard.service's working set twice for
                # exactly this reason (202 MiB and 248 MiB, both floors).
                row["state"] = "censored"
            if delta is not None and delta >= THROTTLE_DELTA_MIN and row["state"] == "ok":
                row["state"] = "throttling"

        if row["state"] == "ok" and working_set is None and _CGROUP_PATHS.get() is not None:
            row["state"] = "working_set_unknown"
        rows.append(row)

    return rows


def _row_detail(row: HeadroomRow) -> str:
    """The one line an operator reads on the console row."""
    if row["state"] == "declared_off":
        return (
            f"declared off, observed 0 MiB, retained cap {row['max_mb']} MiB "
            f"({row.get('provenance')}, {row.get('reason')})"
        )
    if row["state"] == "unmeasurable":
        return "no cgroup -- not running, or the unit is gone (see the service check)"
    parts: list[str] = []
    if row["high_mb"] is None:
        parts.append(f"{row['current_mb']} MiB, NO soft cap (no reclaim window)")
    else:
        parts.append(
            f"{row['current_mb']}/{row['high_mb']} MiB soft "
            f"({row.get('used_fraction', 0) * 100:.0f}%)"
        )
    if row["max_mb"] is not None:
        parts.append(f"max {row['max_mb']} MiB")
    if row["peak_mb"] is not None:
        parts.append(f"peak {row['peak_mb']} MiB")
    if row["throttle_delta"] is None:
        # Not "0". No baseline, or the cgroup was recreated -- neither of which
        # is evidence that nothing throttled.
        parts.append("throttle delta unknown (no baseline yet)")
    else:
        parts.append(f"+{row['throttle_delta']} throttle events this tick")
    if row["censored"]:
        parts.append("CENSORED: peak has reached the soft cap, so current is a FLOOR")
    # Only where it changes the reading: a unit sitting high on its cap whose
    # charge is mostly reclaimable page cache is not short of memory, and the
    # row would otherwise be read as demand. dashboard.service, 2026-08-16:
    # 411/420 MiB soft (98%) of which 183 MiB was working set.
    ws = row.get("working_set_mb")
    if row["state"] == "working_set_unknown":
        parts.append("working set unknown (anon or swap unreadable)")
    current = row["current_mb"]
    if (
        ws is not None
        and current
        and row.get("used_fraction", 0) >= 0.90
        and ws < 0.75 * current
    ):
        parts.append(
            f"working set {ws} MiB -- the rest is reclaimable page cache, "
            f"not demand"
        )
    return ", ".join(parts)


# The row states that are findings, and the envelope status each implies. The
# console's vocabulary is ok/attention/error; this table is the only place the
# mapping lives so a new row state cannot silently inherit "ok".
_STATE_STATUS = {
    "ok": "ok",
    "declared_off": "ok",
    "throttling": "attention",
    "tight": "attention",
    "censored": "attention",
    "unmeasurable": "attention",
    "working_set_unknown": "attention",
    "over_soft_cap": "error",
    "no_soft_cap": "error",
}


def _optional_mib(value: int | None, scale: int = MIB) -> str:
    return f"{value / scale:g} MiB" if value is not None else "unknown"


def _group_detail(group: BatchObservation) -> str:
    members = ", ".join(
        unit if unit == declaration else f"{unit} ({declaration})"
        for unit, declaration in sorted(group.members.items())
    )
    return (
        f"reserved {_optional_mib(group.reserved_mib, 1)} of {group.declared_mib} MiB declared. "
        f"Qualified service instances {members or 'none'}"
    )


def emit_headroom_check(spec: ObservationSpec, breaches: list[str], hygiene: list[str],
                        *, dry_run: bool = False,
                        pauses: dict[str, WorkloadPause] | None = None,
                        batch_groups: dict[str, BatchObservation] | None = None,
                        batch: BatchCapacity | None = None) -> str | None:
    """Publish the fleet-check envelope the console discovers by S3 prefix.

    Imported lazily and never allowed to raise: --declared runs in CI, where
    nousergon-lib is not installed, and a check must not go red because its
    telemetry did (the emitter itself makes the same guarantee on the S3 side).
    """
    try:
        from nousergon_lib import fleet_check_result as fcr
    except ImportError:
        print("check_memory_budget: nousergon_lib.fleet_check_result "
              "unavailable -- console row NOT published", file=sys.stderr)
        return None

    rows = headroom_rows(spec, pauses)
    findings = [{"key": r["unit"], "detail": _row_detail(r)} for r in rows]

    # Timer jobs get rows too, declared as batch rather than silently dropped.
    # Their cgroups exist only while running, so an absent one is expected here
    # and must not read as a finding -- but neither may the unit vanish from the
    # surface (observability-policy.md §8.3 forbids a component disappearing).
    for job in spec.get("timer_jobs") or []:
        if pauses and job["unit"] in pauses:
            row = _paused_headroom_row(job, pauses[job["unit"]])
            findings.append({"key": row["unit"], "detail": _row_detail(row)})
            continue
        findings.append({
            "key": job["unit"],
            "detail": f"batch unit, cap {job['memory_max']} -- no cgroup between "
                      f"runs, so headroom is not evaluable at rest (by design)",
        })

    for unit, group in (batch_groups or {}).items():
        findings.append({"key": unit, "detail": _group_detail(group)})
    if batch is not None:
        findings.append({
            "key": "batch headroom",
            "detail": (
                f"batch slice reserves {_optional_mib(batch.reserved_mib, 1)}. "
                f"{_optional_mib(batch.required_bytes)} required against {_optional_mib(batch.headroom_bytes)} available"
            ),
        })
    for b in breaches:
        findings.append({"key": "BREACH", "detail": b})
    for h in hygiene:
        findings.append({"key": "hygiene", "detail": h})

    status = fcr.STATUS_OK
    if breaches:
        status = fcr.STATUS_ERROR
    for r in rows:
        implied = _STATE_STATUS.get(r["state"], fcr.STATUS_ERROR)
        if implied == fcr.STATUS_ERROR:
            status = fcr.STATUS_ERROR
        elif implied == fcr.STATUS_ATTENTION and status == fcr.STATUS_OK:
            status = fcr.STATUS_ATTENTION
    if hygiene and status == fcr.STATUS_OK:
        status = fcr.STATUS_ATTENTION

    # The summary names the TIGHTEST unit, because that is the one that decides
    # whether the next cap raise is coming. A summary that reports an average
    # would have read comfortably on 2026-07-31, when dashboard.service sat at
    # 98.5% of its soft cap and the box had 1688 MiB free.
    measured = [r for r in rows if r.get("used_fraction") is not None]
    throttled = [r for r in rows if (r["throttle_delta"] or 0) >= THROTTLE_DELTA_MIN]
    if measured:
        worst = max(measured, key=lambda r: r.get("used_fraction", 0.0))
        summary = (f"{worst['unit']} at {worst.get('used_fraction', 0.0) * 100:.0f}% of its "
                   f"soft cap ({worst['current_mb']}/{worst['high_mb']} MiB); "
                   f"{len(throttled)} unit(s) throttling this tick")
    else:
        summary = "no unit's memory could be measured -- headroom is unknown, not fine"
    if breaches:
        summary = f"{len(breaches)} budget breach(es); " + summary

    return fcr.emit_result(
        check_id=CHECK_ID, label=CHECK_LABEL, status=status, summary=summary,
        cadence_minutes=CHECK_CADENCE_MINUTES, findings=findings, dry_run=dry_run,
    )


# Memory drop-ins that legitimately exist without a budget.yaml entry.
# BY NAME WITH A REASON, for the same argument the manifest exclusions carry: a
# bare "ignore anything unexpected" cannot say what it is ignoring.
#
# EMPTY as of 2026-07-29. Its only entry was morning-signal.service, suppressed
# as "timer-driven, out of this budget's scope" -- which meant its 900M cap, the
# largest single claim on the box's headroom, was known to this file only as a
# name on an ignore list. It is now DECLARED in budget.yaml's `timer_jobs:`
# instead, so it is drift-checked and counted like everything else. Prefer
# declaring to suppressing: an entry here says "we looked and it is fine", and
# nothing re-examines that claim.
DROPIN_ALLOW: set[str] = set()

_DROPIN_ROOT = pathlib.Path("/etc/systemd/system")

# `systemctl set-property --runtime <unit> MemoryMax=...` writes here, e.g.
# /run/systemd/system.control/metron-api.service.d/50-MemoryMax.conf. systemd
# merges drop-ins from BOTH /etc/systemd/system and /run/systemd/system.control
# (plus /usr/lib), and /run wins ties by mount precedence regardless of
# filename -- so a --runtime override outranks the generated
# /etc/.../99-resource-limits.conf no matter what it is named.
#
# Root-owned and cleared on reboot: its absence is the normal case, not a
# finding, and a test must not assume it persists. Module constant, same
# pattern as _DROPIN_ROOT and _CGROUP_ROOT, so it is testable off-box.
#
# alpha-engine-config-I6277: measured live on i-09b539c844515d549,
# 2026-08-03 17:11-17:40 UTC -- metron-api.service ran with an EFFECTIVE
# MemoryHigh/MemoryMax of 480M/560M while budget.yaml declared 280M/350M and
# the /etc drop-in agreed with budget.yaml. `daemon-reload` does not touch
# /run, so re-running install-resource-limits.sh after such a drift silently
# changes nothing on the running unit.
_RUNTIME_DROPIN_ROOT = pathlib.Path("/run/systemd/system.control")


def runtime_dropin_overrides(unit: str) -> list[str]:
    """Memory-setting drop-ins for `unit` under systemd's --runtime tier.

    Returns the conf file paths (as strings) so the caller can name them
    verbatim in a finding. Empty list is the normal case -- most units have no
    live override -- and is returned rather than raised for a missing
    _RUNTIME_DROPIN_ROOT/<unit>.d directory, which is expected whenever no
    --runtime property has ever been set or the box has rebooted since.
    """
    unit_dir = _RUNTIME_DROPIN_ROOT / f"{unit}.d"
    found: list[str] = []
    if not unit_dir.is_dir():
        return found
    for conf in sorted(unit_dir.glob("*.conf")):
        try:
            body = conf.read_text()
        except OSError:
            continue
        if "MemoryMax=" in body or "MemoryHigh=" in body:
            found.append(str(conf))
    return found


def uncensor_deadline(svc: BudgetedUnit) -> "_dt.datetime | None":
    """Parse a service's optional `uncensor_until: <ISO8601>` key.

    A malformed value is treated as ABSENT, not raised: a typo in a
    measurement-window field must fail toward the loud outcome (an ordinary
    breach) rather than crash the whole check.
    """
    raw = svc.get("uncensor_until")
    if not raw:
        return None
    try:
        deadline = _dt.datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    if deadline.tzinfo is None:
        deadline = deadline.replace(tzinfo=_dt.timezone.utc)
    return deadline


def uncensor_active(svc: BudgetedUnit, now: "_dt.datetime | None" = None) -> bool:
    """True while `svc` declares an uncensor_until that has not yet passed.

    This is the measurement window alpha-engine-config-I6263's
    `systemctl set-property --runtime` procedure needs: the live cap
    genuinely must exceed the declared one for a while to un-censor a
    reading. Absence of the key, or a deadline already in the past, is NOT
    active -- an abandoned measurement gets LOUDER (a breach), never quieter.
    """
    deadline = uncensor_deadline(svc)
    if deadline is None:
        return False
    now = now or _dt.datetime.now(_dt.timezone.utc)
    return now < deadline


def orphan_dropins(budget_units: set[str]) -> list[str]:
    """Find installed memory drop-ins that no budget entry owns.

    install-resource-limits.sh only ever visits units listed in budget.yaml, so
    a drop-in belonging to a unit that is NOT listed is never inspected, never
    cleaned up, and never checked -- it is invisible to the whole mechanism
    while still being live systemd config.

    Found on 2026-07-28: alpha-engine-dashboard.service.d/memory-limit.conf,
    setting MemoryMax=300M/MemoryHigh=250M for a unit that does not exist at all
    (`systemctl is-enabled` -> "No such file or directory"). Harmless in that
    instance only because the unit is absent; the same gap would just as happily
    hide a stale cap on a unit that IS running, which is precisely the
    "hand-edited drop-in" class this script's docstring claims to catch.
    """
    found = []
    for conf in sorted(_DROPIN_ROOT.glob("*.service.d/*.conf")):
        try:
            body = conf.read_text()
        except OSError:
            continue
        if "MemoryMax=" not in body and "MemoryHigh=" not in body:
            continue
        unit = conf.parent.name[: -len(".d")]
        if unit in budget_units or unit in DROPIN_ALLOW:
            continue
        unit_exists = (_DROPIN_ROOT / unit).exists() or any(
            pathlib.Path(d, unit).exists()
            for d in ("/usr/lib/systemd/system", "/lib/systemd/system")
        )
        found.append(
            f"ORPHAN drop-in {conf}: sets memory limits for {unit}, which has no "
            f"budget.yaml entry"
            + ("" if unit_exists else " and no unit file on disk")
            + ". Either add it to the budget or delete the drop-in -- an "
            "unowned limit is live config that nothing reviews."
        )
    return found


def read_ram_mb(path: pathlib.Path) -> int:
    for line in path.read_text().splitlines():
        if line.startswith("MemTotal:"):
            values = line.split()
            if len(values) >= 2:
                ram = int(values[1]) // 1024
                if ram > 0:
                    return ram
            raise ValueError(f"{path}: invalid MemTotal")
    raise RuntimeError(f"MemTotal not found in {path}")


def ram_mb_from_proc() -> int:
    return read_ram_mb(MEMINFO)


def live_ram_mb(meminfo: pathlib.Path) -> int:
    return ram_mb_from_proc() if meminfo == MEMINFO else read_ram_mb(meminfo)


# ── Category attribution: what box_health.sh puts in the ALERT ─────────────
#
# box_health.sh used to render this check's verdict as
# `memory budget: BREACH (detail in journal)` and
# `notice: memory budget observation hygiene (detail in journal)` — a message
# that names no finding and instructs the reader to go and read a journal that
# the emitter had already read. Emit the answer, not the assignment.
#
# It could not simply interpolate the finding text: those strings carry live
# byte counts ("holds 185 MB (1.7x)") that move between ticks, and box_health's
# confirm-on-retry intersection matches problem lines byte-for-byte while the
# critical tier derives its dedup key from the problem SET. A moving substring
# there produces a finding that can never confirm and a page that re-keys
# forever — the defect already paid for at #648 (the cgroup throttle's
# "33x/51x/56x") and I8678 (the alert-drain's live age).
#
# So the alert carries the CATEGORY SET: a sorted, de-duplicated list of labels
# from a closed vocabulary. Stable for as long as the condition is, actionable
# without leaving the message, and the full text still goes to the journal
# unchanged.
#
# THE MATCHER LIVES HERE, beside the strings it matches, deliberately. A
# consumer-side parser in box_health.sh would be a second implementation of
# this file's own message shapes, free to drift the moment one of them is
# reworded — the exact fork this fleet keeps paying for. Adding a finding
# without a row here is visible immediately, as `unattributed`.
#
# ORDERED MOST-SPECIFIC-FIRST with an EXPLICIT terminal branch. No plausible
# default: a finding nobody anticipated is reported as `unattributed`, never
# folded into whichever neighbouring label happened to be last.
_FINDING_CATEGORIES: tuple[tuple[str, str], ...] = (
    # Live runtime override — checked BEFORE plain cap drift, because the
    # override message CONTAINS the drift message and the override is the
    # actionable half (a `systemctl revert`, not a re-run of the installer).
    ("LIVE OVERRIDE", "runtime-cap-override"),
    ("uncensor_until", "uncensor-window-active"),
    ("MemoryMax drift", "cap-drift"),
    ("paused workload memory", "workload-pause-drift"),
    ("memory population incomplete", "memory-population-incomplete"),
    ("workload pause policy unreadable", "workload-pause-policy"),
    ("ORPHAN drop-in", "orphan-dropin"),
    ("CENSORED reading", "censored-observation"),
    ("APPROACHING its soft cap", "approaching-cap"),
    ("OVER-PROVISIONED", "over-provisioned-cap"),
    ("peak marks not writable", "peak-marks-unwritable"),
    ("memory.stat unreadable for", "working-set-unmeasurable"),
    ("no cgroup for", "unit-unmeasurable"),
    ("declares ram_mb=", "ram-declaration-drift"),
    ("aggregate MemoryMax", "aggregate-overcommit"),
    ("steady-state working set", "steady-state-overcommit"),
    ("timer-job caps total", "timer-job-headroom"),
    ("release cap unknown", "release-cap-unknown"),
)


def finding_category(line: str) -> str:
    """One label from the closed vocabulary, or an explicit `unattributed`."""
    for needle, label in _FINDING_CATEGORIES:
        if needle in line:
            return label
    return "unattributed"


def category_summary(lines: list[str]) -> str:
    """The sorted, de-duplicated category set for a run's findings.

    Sorted so the string is a function of the SET and not of the order the
    checks happened to run in — an alert whose text depends on evaluation order
    would re-key on a reordering that changed nothing.
    """
    return ",".join(sorted({finding_category(ln) for ln in lines if ln.strip()}))


def main() -> int:
    ap = argparse.ArgumentParser()
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--declared", action="store_true",
                      help="check budget.yaml against itself (CI mode)")
    mode.add_argument("--installed", action="store_true",
                      help="check systemd's loaded values and assert no drift (on-box mode)")
    mode.add_argument("--propose-caps", action="store_true",
                      help="derive per-unit caps from live peaks and print the proposal "
                           "set as JSON (on-box; writes nothing, see I7291)")
    mode.add_argument("--preflight", action="store_true",
                      help="reconcile live memory coverage before applying resource limits")
    mode.add_argument("--maintain-active", nargs="+", metavar="UNIT",
                      help="verify that existing application units may be restarted")
    mode.add_argument("--sample", action="store_true",
                      help="produce the current memory reconciliation as JSON")
    ap.add_argument("--budget", type=pathlib.Path, default=BUDGET)
    ap.add_argument("--cgroup-root", type=pathlib.Path, default=_CGROUP_ROOT)
    ap.add_argument("--meminfo", type=pathlib.Path, default=MEMINFO)
    ap.add_argument("--batch-profile", type=pathlib.Path, default=BATCH_PROFILE,
                    help=f"batch slice profile (default: {BATCH_PROFILE})")
    ap.add_argument("--quiet", action="store_true", help="only print on failure")
    ap.add_argument("--emit-check", action="store_true",
                    help="publish the per-unit headroom fleet-check envelope to "
                         "the console surface (implies --installed)")
    ap.add_argument("--dry-run", action="store_true",
                    help="with --emit-check, build the envelope but write nothing")
    args = ap.parse_args()
    # --emit-check renders live cgroup facts, which exist only on the box. Off-box
    # there is nothing to render, and publishing a declared-mode envelope would put
    # numbers on the console that no cgroup ever produced.
    installed = (args.installed or args.emit_check) and not args.declared

    spec = cast("MemoryBudget", yaml.safe_load(args.budget.read_text()))
    profile: BatchProfile | None = None
    profile_error: str | None = None
    try:
        profile = load_batch_profile(args.batch_profile, application_units=(s["unit"] for s in spec["services"]))
    except ValueError as error:
        profile_error = str(error)
    if profile is not None:
        spec["ram_mb"] = profile.expected_ram_mib

    if args.maintain_active:
        try:
            findings = (
                [profile_error] if profile_error else
                maintenance_findings(spec, args.maintain_active, load_workload_pauses())
            )
        except (OSError, RuntimeError, ValueError) as error:
            findings = [str(error)]
        for finding in findings:
            print(f"memory maintenance refused: {finding}", file=sys.stderr)
        return int(bool(findings))

    snapshot = None
    pauses: dict[str, WorkloadPause] = {}
    if installed or args.sample or args.preflight or args.propose_caps:
        try:
            if profile_error:
                raise ValueError(profile_error)
            pauses = load_workload_pauses()
            if profile is None:
                snapshot = capture(spec, pauses, args.cgroup_root)
            else:
                snapshot = capture(spec, pauses, args.cgroup_root, profile=profile)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            snapshot = Snapshot(
                _dt.datetime.now(_dt.timezone.utc).isoformat(), {}, {}, [str(error)],
                batch_profile=profile, batch_profile_error=profile_error,
            )
    elif profile_error:
        print(profile_error, file=sys.stderr)
        return 1
    if args.sample:
        assert snapshot is not None
        print(json.dumps(memory_sample(spec, snapshot, args.meminfo)))
        return 0
    if args.preflight:
        assert snapshot is not None
        try:
            findings = admission_findings(spec, snapshot, live_ram_mb(args.meminfo))
        except (OSError, RuntimeError, ValueError) as error:
            findings = [str(error)]
        for finding in findings:
            print(f"memory admission refused: {finding}", file=sys.stderr)
        return int(bool(findings))

    token = _CGROUP_PATHS.set(snapshot.paths) if snapshot is not None else None
    try:
        if args.propose_caps:
            if snapshot is not None and not snapshot.paths:
                print("cannot observe service cgroups: " + "; ".join(snapshot.findings), file=sys.stderr)
                return 3
            print(json.dumps(collect_proposals(spec), indent=2))
            return 0
        return check_budget(args, spec, snapshot, pauses, ram_from_box=profile is not None)
    finally:
        if token is not None:
            _CGROUP_PATHS.reset(token)


def installed_caps(unit: str) -> dict[str, str]:
    """The memory caps the last budget install wrote for `unit` (its generated
    99-resource-limits.conf); empty when no drop-in is installed.

    Maintenance compares the loaded unit with these, not with the incoming
    budget.yaml: a deploy that changes a unit's caps installs them later
    (install-resource-limits.sh, which checks the new sum itself), so comparing
    the loaded caps with the new file refused every cap change forever
    (crucible-dash-api, 2026-12-14 to 2026-12-18). Drift, where the loaded
    unit no longer matches what was installed, is still refused.
    """
    conf = _DROPIN_ROOT / f"{unit}.d" / "99-resource-limits.conf"
    if not conf.is_file():
        return {}
    caps: dict[str, str] = {}
    for line in conf.read_text(encoding="utf-8").splitlines():
        key, sep, value = line.strip().partition("=")
        if sep and key in ("MemoryHigh", "MemoryMax", "MemorySwapMax") and value:
            caps[key] = value
    return caps


def maintenance_findings(
    spec: ObservationSpec, units: list[str], pauses: dict[str, WorkloadPause],
) -> list[str]:
    """Only a confirmed active unit at its existing limits qualifies for maintenance."""
    budget = {row["unit"]: row for row in spec["services"]}
    problems: list[str] = []
    for unit in units:
        declaration = budget.get(unit)
        if declaration is None:
            problems.append(f"{unit}: outside the active application budget")
            continue
        state = systemd_show(unit, "ActiveState")
        if state != "active" or systemd_show(unit, "LoadState") != "loaded":
            problems.append(f"{unit}: not already active; requires capacity admission")
            continue
        names = service_names(systemd_show(unit, "Names"))
        if unit not in names or names.intersection(pauses):
            problems.append(f"{unit}: service identity is unknown or declared paused")
            continue
        path = cgroup_directory(unit)
        if not path.is_dir():
            problems.append(f"{unit}: no existing cgroup under its loaded ControlGroup")
            continue
        caps = installed_caps(unit)
        if not {"MemoryHigh", "MemoryMax"} <= caps.keys():
            problems.append(f"{unit}: no installed drop-in with both MemoryHigh and MemoryMax")
            continue
        for prop, want in caps.items():
            if parse_bytes(systemd_show(unit, prop)) != parse_bytes(want):
                problems.append(f"{unit}: loaded {prop} differs from its installed budget")
    return problems


class ReleaseReservation(NamedTuple):
    """What each release-capped unit reserves. One reader for every mode."""
    steady: dict[str, int]  # counted in the T1-1 sum
    oneshot: dict[str, int]  # live-mode one-shots, counted in batch `required`
    unknown: set[str]  # live-mode units with no admitted cap: nothing to reserve
    problems: list[str]  # every refused release_cap_verdict(), as its finding


def release_reservation(spec: ObservationSpec, snapshot: Snapshot | None) -> ReleaseReservation:
    """Read release_cap_verdict()'s results (Snapshot.release_caps), nothing else.

    Declared-mode rows reserve their declared cap. Live-mode rows reserve the
    cap their verdict admitted, whatever the unit's run state, so a stopped or
    paused one-shot reserves too. Every refused verdict is a problem. Without
    a snapshot (--declared) a live row has no value and is left out; the
    caller lists it as read on-box."""
    steady: dict[str, int] = {}
    oneshot: dict[str, int] = {}
    unknown: set[str] = set()
    problems: list[str] = []
    oneshots = live_release_oneshots(spec, snapshot)
    for unit, declared in release_capped_caps(spec, snapshot).items():
        if declared is not None:
            steady[unit] = declared
        elif snapshot is not None:
            verdict = snapshot.release_caps.get(unit)
            if verdict is None or verdict.bytes is None:
                unknown.add(unit)
                if verdict is None:
                    problems.append(CapVerdict(unit, None, "not_loaded", "systemd inventory").finding)
            else:
                (oneshot if unit in oneshots else steady)[unit] = verdict.bytes
    if snapshot is not None:
        problems += [verdict.finding for verdict in snapshot.release_caps.values() if not verdict.ok]
    return ReleaseReservation(steady, oneshot, unknown, problems)


def _unknown_oneshot(unit: str) -> str:
    return f"release cap unknown: {unit}: one-shot cap: batch headroom unverified"


def _checks_batch(spec: ObservationSpec, snapshot: Snapshot | None) -> bool:
    """Batch headroom is evaluated for a batch profile, timer jobs or live one-shots."""
    return snapshot is not None and (
        snapshot.batch_profile is not None or snapshot.batch_profile_error is not None
        or bool(spec.get("timer_jobs")) or bool(live_release_oneshots(spec, snapshot))
    )


class BatchCapacity(NamedTuple):
    reserved_mib: int | None
    required_bytes: int | None
    headroom_bytes: int | None
    findings: list[str]


def batch_capacity(spec: MemoryBudget, snapshot: Snapshot, ram_mb: int | None) -> BatchCapacity:
    """Use the tighter of reserve-adjusted working set and legacy charge headroom."""
    reserved = snapshot.batch_reserved_mib
    findings = [message for row in snapshot.batch_groups.values() for message in row.findings]
    if snapshot.batch_profile_error:
        return BatchCapacity(None, None, None, [snapshot.batch_profile_error])
    if reserved is None and not findings:
        findings.append("batch slice limits and membership could not be verified")
    required = reserved * MIB if reserved is not None else None
    grouped = snapshot.grouped_units
    for declaration in spec.get("timer_jobs") or []:
        unit = declaration["unit"]
        observed = snapshot.observation(unit)
        proposed = parse_bytes(declaration["memory_max"])
        cap = None
        if observed is not None:
            if observed.memory_max is not None:
                try:
                    cap = parse_bytes(observed.memory_max)
                except ValueError:
                    findings.append(f"{unit}: live timer-job MemoryMax is invalid")
            elif observed.state == "declared-off":
                cap = proposed
        if cap is None:
            findings.append(f"{unit}: live timer-job capacity cap is unknown")
            required = None
            continue
        if snapshot.aliases.get(unit, unit) in grouped:
            # The parent limits replace the child's contribution to the sum.
            # The independently declared child limit still has to be in place.
            if cap != proposed:
                findings.append(f"{unit} (timer job): MemoryMax drift under the batch slice")
        elif required is not None:
            required += max(proposed, cap)
    # Live-mode one-shots reserve their loaded cap on top of everything else,
    # running or not: a timer can start them at any moment.
    release = release_reservation(spec, snapshot)
    for unit in sorted(release.unknown):
        if unit in live_release_oneshots(spec, snapshot):
            findings.append(_unknown_oneshot(unit))
            required = None
    if required is not None:
        required += sum(release.oneshot.values())

    headroom = None
    if ram_mb is None:
        findings.append("cannot verify batch headroom without MemTotal")
    else:
        profile = snapshot.batch_profile
        if profile is not None and abs(ram_mb - profile.expected_ram_mib) > profile.expected_ram_mib * 0.05:
            findings.append(f"batch profile declares ram_mb={profile.expected_ram_mib} but the box has {ram_mb} MiB")
        ceiling = int(ram_mb * (1 - float(spec["reserve_fraction"]))) * MIB
        if snapshot.admission_working_set_bytes is None:
            findings.append("two complete admission samples are required to verify timer-job headroom")
        else:
            available: list[int] = []
            for cut in snapshot.admission_cuts:
                if cut.application_charge_bytes is None:
                    findings.append("application memory.current is unknown; cannot verify timer-job headroom")
                    break
                # The reserve uses the inclusive anon+swap cut. The legacy
                # raw-charge check uses application memory.current and measured
                # process-free leaf charges, excluding other services' file cache.
                available.append(min(ceiling - sum(cut.working_sets.values()),
                                     ram_mb * MIB - cut.application_charge_bytes - cut.retained_leaf_bytes))
            if len(available) == len(snapshot.admission_cuts):
                headroom = min(available)
                if required is not None and required > headroom:
                    findings.append(
                        f"timer-job caps total {required / MIB:g} MiB against at most "
                        f"{headroom / MIB:g} MiB of application headroom ({required - headroom} bytes short)"
                    )
    return BatchCapacity(reserved, required, headroom, findings)


def _steady_state_finding(snapshot: Snapshot, limit: int) -> str | None:
    if any(sum(cut.working_sets.values()) > limit for cut in snapshot.admission_cuts):
        return f"steady-state working set exceeds {limit / MIB:g} MiB (T1-8)"
    if snapshot.admission_working_set_bytes is None:
        return "two complete admission samples are required to evaluate steady state (T1-8)"
    return None


def admission_findings(spec: MemoryBudget, snapshot: Snapshot, ram_mb: int) -> list[str]:
    """Evaluate complete coverage, current demand and declared/installed caps."""
    reports = list(dict.fromkeys(snapshot.findings + snapshot.admission_findings))
    declared_ram = int(spec["ram_mb"])
    has_profile = snapshot.batch_profile is not None or snapshot.batch_profile_error is not None
    if not has_profile and abs(ram_mb - declared_ram) > declared_ram * 0.05:
        reports.append(f"RAM {ram_mb} MiB differs from declared {declared_ram} MiB")
    steady_limit = int(ram_mb * MIB * float(spec["max_steady_state_fraction"]))
    if finding := _steady_state_finding(snapshot, steady_limit):
        reports.append(finding)
    reports.extend(t1_1_findings(spec, snapshot, ram_mb))
    if _checks_batch(spec, snapshot):
        reports.extend(batch_capacity(spec, snapshot, ram_mb).findings)
    return list(dict.fromkeys(reports))


def t1_1_findings(spec: MemoryBudget, snapshot: Snapshot, ram_mb: int) -> list[str]:
    """The T1-1 aggregate over live capacity caps, shared by --preflight and --sample."""
    reports: list[str] = []
    ceiling = int(ram_mb * (1 - float(spec["reserve_fraction"]))) * MIB
    cap_limit = int(ceiling * float(spec["max_overcommit_ratio"]))
    service_caps = 0
    for declaration in spec["services"]:
        unit = declaration["unit"]
        observed = snapshot.observation(unit)
        proposed = parse_bytes(declaration["memory_max"])
        if observed is None or observed.memory_max is None:
            if observed is None or observed.state != "declared-off":
                reports.append(f"{unit}: live capacity cap is unknown")
            cap = proposed
        else:
            cap = max(proposed, parse_bytes(observed.memory_max))
        service_caps += cap
    retained = sum(
        parse_bytes(row.memory_max) for row in snapshot.rows.values()
        if row.classification == "paused-application" and row.memory_max is not None
    )
    # Release-capped units count whether or not they run: a declared-mode row at
    # its declared cap (reconcile() refuses any loaded MemoryMax that differs),
    # a live-mode row at its loaded MemoryMax. Live one-shots go to batch below.
    release = release_reservation(spec, snapshot)
    reports.extend(release.problems)
    release_caps = sum(release.steady.values())
    if service_caps + retained + release_caps > cap_limit:
        reports.append(
            f"aggregated application, release-capped and retained resume caps exceed "
            f"{cap_limit / MIB:g} MiB (T1-1)"
        )
    return reports


def memory_sample(spec: MemoryBudget, snapshot: Snapshot, meminfo: pathlib.Path) -> dict[str, object]:
    """Record v3 totals from the highest full cut, retaining per-unit observations."""
    selected = snapshot.highest_admission_cut
    total = sum(selected.working_sets.values()) if selected is not None else None
    findings = list(snapshot.findings)
    if total is None and not findings:
        findings.append("missing complete admission samples")
    ram = None
    line = None
    fraction = None
    try:
        ram = read_ram_mb(meminfo)
        fraction = float(spec["max_steady_state_fraction"])
        if ram <= 0 or not 0 < fraction <= 1:
            raise ValueError("invalid MemTotal or max_steady_state_fraction")
        line = int(ram * MIB * fraction)
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as error:
        findings.append(f"cannot derive the T1-8 line: {error}")
    rows = snapshot.rows
    application_units = {svc["unit"]: snapshot.observation(svc["unit"]) for svc in spec["services"]}
    application_units.update({unit: row for unit, row in rows.items() if row.classification == "paused-application"})
    admission = list(dict.fromkeys(snapshot.admission_findings + release_reservation(spec, snapshot).problems))
    if line is not None and (finding := _steady_state_finding(snapshot, line)):
        admission.append(finding)
    try:
        if ram is None or ram <= 0:
            raise ValueError("MemTotal unknown")
        admission.extend(t1_1_findings(spec, snapshot, ram))
    except (KeyError, TypeError, ValueError) as error:
        admission.append(f"cannot evaluate the T1-1 aggregate ({type(error).__name__} in memory_sample)")
    admission = list(dict.fromkeys(admission))
    sample: dict[str, object] = {
        "schema_version": 3,
        "ts": selected.finished_at if selected is not None else snapshot.timestamp,
        "total_mib": None if total is None else total // MIB,
        "known_application_mib": snapshot.known_application_bytes // MIB,
        "sampled_admission_working_set_bytes": total,
        "admission_cuts": [asdict(cut) for cut in snapshot.admission_cuts],
        "mem_total_mib": ram,
        "max_steady_state_fraction": fraction,
        "t1_8_line_mib": None if line is None else line // MIB,
        "at_or_over_t1_8": None if line is None or total is None else total >= line,
        "coverage_complete": not findings,
        "findings": findings,
        "admission_findings": admission,
        "units": {
            unit: None if row is None or row.working_set_bytes is None else row.working_set_bytes // MIB
            for unit, row in sorted(application_units.items())
        },
        "unit_observations": {unit: asdict(row) for unit, row in rows.items()},
    }
    has_profile = snapshot.batch_profile is not None or snapshot.batch_profile_error is not None
    if _checks_batch(spec, snapshot):
        capacity = batch_capacity(spec, snapshot, ram)
        sample["admission_findings"] = list(dict.fromkeys(admission + capacity.findings))
        if has_profile:
            sample["batch_memory"] = {
                "expected_ram_mib": snapshot.batch_profile.expected_ram_mib if snapshot.batch_profile else None,
                "reserved_mib": capacity.reserved_mib,
                "required_mib": capacity.required_bytes // MIB if capacity.required_bytes is not None else None,
                "headroom_mib": capacity.headroom_bytes // MIB if capacity.headroom_bytes is not None else None,
                "groups": {unit: asdict(row) for unit, row in snapshot.batch_groups.items()},
                "findings": capacity.findings,
            }
    return sample


def check_budget(
    args: argparse.Namespace, spec: MemoryBudget, snapshot: Snapshot | None, pauses: dict[str, WorkloadPause],
    *, ram_from_box: bool = False,
) -> int:
    installed = snapshot is not None
    uses_batch_profile = snapshot is not None and (
        snapshot.batch_profile is not None or snapshot.batch_profile_error is not None
    )
    reserve = float(spec["reserve_fraction"])

    # Two lists, deliberately not one. `breaches` are invariant violations and
    # page; `hygiene` are findings about the QUALITY OF THE MEASUREMENT and do
    # not. Merging them is what made a stale number page like a full box.
    breaches: list[str] = []
    hygiene: list[str] = []
    verified_pauses: dict[str, WorkloadPause] = {}
    absent_pauses: set[str] = set()
    # One reader for release-capped reservations in every mode. A live-mode
    # unit whose loaded cap is unknown, infinite or unreloaded is a breach here
    # whether or not it is running, not an admission note.
    release = release_reservation(spec, snapshot)
    if snapshot is not None:
        breaches.extend(f"memory population incomplete: {finding}" for finding in snapshot.findings)
        # A refused release cap is always a breach under its own category
        # (`release-cap-unknown`), running or not: it is never a population
        # finding, so its alert identity survives a one-shot exiting.
        breaches.extend(release.problems)
        hygiene.extend(f"memory admission unavailable: {finding}" for finding in snapshot.admission_findings
                       if finding not in snapshot.findings and finding not in release.problems)
        for unit, pause in pauses.items():
            row = snapshot.observation(unit)
            if row is not None and row.state == "declared-off":
                verified_pauses[unit] = pause
                if row.load_state == "not-found":
                    absent_pauses.add(unit)

    # In --installed mode the real RAM is authoritative: it catches a resize
    # that nobody reflected back into budget.yaml, in either direction.
    if installed:
        ram_mb = live_ram_mb(args.meminfo)
        declared_ram = int(spec["ram_mb"])
        if not uses_batch_profile and abs(ram_mb - declared_ram) > declared_ram * 0.05:
            print(f"BREACH: budget.yaml declares ram_mb={declared_ram} but the box "
                  f"has {ram_mb} MB. Re-budget after an instance resize.",
                  file=sys.stderr)
            # This path returns before the aggregate emit below, so it carries
            # its own category line. Without it the alert would render an empty
            # category set for a real breach — a message that says less than
            # the one it replaced, which is the failure mode this whole change
            # exists to remove.
            print("box-health-categories: ram-declaration-drift", file=sys.stderr)
            return 1
    else:
        ram_mb = int(spec["ram_mb"])

    ceiling_mb = int(ram_mb * (1 - reserve))

    total_bytes = 0
    # Credited sum: identical to total_bytes except a service currently inside
    # its declared uncensor_until window has its contribution capped at its
    # DECLARED memory_max rather than its inflated live one. This is what lets
    # a deliberate, time-boxed `set-property --runtime` measurement avoid also
    # tripping the aggregate overcommit bound (Bound 1 below) for its
    # duration, without silently excluding the unit from the sum forever --
    # once the window passes the two sums converge again and any real breach
    # reappears automatically.
    total_bytes_credited = 0
    rows: list[tuple[str, int]] = []

    for svc in spec["services"]:
        unit = svc["unit"]
        want = parse_bytes(svc["memory_max"])

        # An uninstalled, verified paused unit has no loaded cap to compare.
        # Its declared cap still counts against the aggregate budget.
        if installed and unit not in absent_pauses:
            try:
                have = parse_bytes(systemd_show(unit, "MemoryMax"))
                have_high = parse_bytes(systemd_show(unit, "MemoryHigh"))
            except RuntimeError as e:
                breaches.append(f"{unit}: {e}")
                continue
            if have != want:
                drift_msg = (
                    f"{unit}: MemoryMax drift -- budget declares "
                    f"{svc['memory_max']} but systemd has "
                    f"{'infinity' if have == sys.maxsize else str(have // 1024**2) + 'M'}"
                )
                # alpha-engine-config-I6277: name the mechanism, not just the
                # effect. Attached to this same drift line rather than emitted
                # separately, per the issue's deliverable -- a reader must not
                # have to correlate two unrelated-looking findings by hand.
                overrides = runtime_dropin_overrides(unit)
                if overrides:
                    drift_msg += (
                        f". LIVE OVERRIDE at {', '.join(overrides)} from "
                        f"`systemctl set-property --runtime` -- this "
                        f"OUTRANKS the generated /etc drop-in. "
                        f"`daemon-reload` does NOT clear "
                        f"/run/systemd/system.control, so re-running "
                        f"install-resource-limits.sh will NOT fix this. "
                        f"Revert with: systemctl revert {unit} -- then "
                        f"IMMEDIATELY re-run install-resource-limits.sh: "
                        f"revert deletes the persistent /etc drop-in too, "
                        f"leaving the unit UNCAPPED until the installer "
                        f"rewrites it (measured on nginx, 2026-08-09)"
                    )
                deadline = uncensor_deadline(svc)
                if deadline is not None and uncensor_active(svc):
                    hygiene.append(
                        drift_msg + f". Inside its declared uncensor_until "
                        f"window (deadline {deadline.isoformat()}) -- "
                        f"reported as hygiene, not a page, until then. "
                        f"Resolve (revert or extend) before the deadline: an "
                        f"abandoned measurement pages again automatically "
                        f"once it passes."
                    )
                elif deadline is not None:
                    breaches.append(
                        drift_msg + f". uncensor_until "
                        f"({deadline.isoformat()}) has PASSED -- this "
                        f"measurement window is abandoned and pages like any "
                        f"other drift."
                    )
                else:
                    breaches.append(drift_msg)
            if have_high == sys.maxsize:
                breaches.append(
                    f"{unit}: MemoryHigh is unset/infinity -- no reclaim window "
                    f"before the hard cap"
                )
            effective = have
        else:
            effective = want

        total_bytes += effective
        total_bytes_credited += (
            min(effective, want) if installed and uncensor_active(svc) else effective
        )
        rows.append((unit, effective))

    if snapshot is not None:
        for unit, row in snapshot.rows.items():
            if row.classification == "paused-application" and row.memory_max is not None:
                retained = parse_bytes(row.memory_max)
                total_bytes += retained
                total_bytes_credited += retained
                rows.append((unit, retained))

    # Release-capped units count in the sum wherever the RAM figure is the
    # box's own: live MemTotal, or the batch profile's expected_ram_mib.
    # budget.yaml's ram_mb predates the box resize that profile records, so
    # off-box without a profile they are listed but not summed. That adds no
    # bound the file did not already have; --declared with a batch profile,
    # --installed and --preflight sum them. A declared-mode row counts its
    # declared cap; its loaded MemoryMax is compared in reconcile(), which
    # reports a mismatch through snapshot.findings / admission_findings above.
    # A live-mode row counts the loaded MemoryMax reconcile() admitted, so it
    # is summed only with a snapshot (--installed here, --preflight and
    # --sample in t1_1_findings); --declared, on-box or off-box, never sums
    # it. One whose cap is unknown is a breach (above).
    release_caps = release.steady
    live_rows = [unit for unit, cap in release_capped_caps(spec).items() if cap is None]
    count_release = installed or ram_from_box
    if count_release:
        for unit, cap in release_caps.items():
            total_bytes += cap
            total_bytes_credited += cap
            rows.append((unit, cap))

    timer_jobs = spec.get("timer_jobs") or []

    if installed:
        # Fold this tick's peaks into the rolling marks (I7294). box_health.sh
        # runs this every 10 minutes, so this IS the observation cadence — the
        # proposal loop and the two stalled soak measurements (I6287, I5276)
        # all read what accumulates here.
        #
        # A write failure is HYGIENE, not a breach: the box is fine, our
        # ability to measure it over time is not. Reported rather than
        # swallowed, because a marks file that silently stopped updating looks
        # exactly like a box whose units never grow.
        try:
            update_peak_marks(
                [(s["unit"], parse_bytes(s["memory_max"]) // 1024**2)
                 for s in spec["services"]]
                + [(e["unit"], None) for e in (spec.get("observe_only") or [])]
            )
        except OSError as exc:
            hygiene.append(
                f"peak marks not writable ({_PEAK_MARKS}): {exc} — every observation "
                f"window on this box restarts from zero until this is fixed")

        # A release-capped row owns its unit's drop-ins too: admission judges the
        # loaded MemoryMax they produce on every run (nousergon-console.service
        # keeps the drop-in its former `services:` row rendered).
        hygiene.extend(orphan_dropins(
            {s["unit"] for s in spec["services"]} | {t["unit"] for t in timer_jobs}
            | {r["unit"] for r in spec.get("release_capped") or []}
        ))
        # Timer jobs are drift-checked exactly like services -- a declared cap
        # that was never installed is the same defect either way. They are only
        # excluded from the SUM below, not from verification.
        for job in timer_jobs:
            unit = job["unit"]
            if unit in absent_pauses:
                continue
            try:
                have = parse_bytes(systemd_show(unit, "MemoryMax"))
                have_high = parse_bytes(systemd_show(unit, "MemoryHigh"))
            except RuntimeError as e:
                breaches.append(f"{unit}: {e}")
                continue
            if have != parse_bytes(job["memory_max"]):
                breaches.append(
                    f"{unit} (timer job): MemoryMax drift -- budget declares "
                    f"{job['memory_max']} but systemd has "
                    f"{'infinity' if have == sys.maxsize else str(have // 1024**2) + 'M'}"
                )
            if have_high != parse_bytes(job["memory_high"]):
                breaches.append(
                    f"{unit} (timer job): MemoryHigh drift -- budget declares "
                    f"{job['memory_high']} but systemd has "
                    f"{'infinity' if have_high == sys.maxsize else str(have_high // 1024**2) + 'M'}"
                )

    total_mb = total_bytes // 1024**2 if total_bytes < sys.maxsize else -1
    total_mb_credited = (
        total_bytes_credited // 1024**2 if total_bytes_credited < sys.maxsize else -1
    )

    # Bound 1: bounded overcommit. Caps are sized for STARTUP PEAKS, which do
    # not coincide across services, so the sum is allowed to exceed the ceiling
    # by a declared ratio -- but only by a declared one. An unbounded sum is the
    # 2.4x accident that cascaded the box on 2026-07-27.
    max_ratio = float(spec["max_overcommit_ratio"])
    allowed_mb = int(ceiling_mb * max_ratio)
    ratio = (total_mb / ceiling_mb) if ceiling_mb and total_mb > 0 else float("inf")
    # `over` is evaluated against the CREDITED sum (alpha-engine-config-I6277):
    # a service's excess above its declared cap does not count against this
    # bound while its uncensor_until window is active. total_mb itself (the
    # real, uncredited sum) is still what gets printed and published -- only
    # the breach/hygiene DECISION is affected.
    over = total_mb_credited > allowed_mb or total_mb_credited < 0
    if not over and (total_mb > allowed_mb or total_mb < 0):
        hygiene.append(
            f"aggregate MemoryMax {total_mb} MB is {ratio:.2f}x the "
            f"{ceiling_mb} MB ceiling (max {max_ratio:.2f}x) -- OVER ONLY "
            f"because of unit(s) inside an active uncensor_until measurement "
            f"window; credited back to their declared caps it is "
            f"{total_mb_credited} MB, within bound. Becomes a hard breach "
            f"automatically once any of those windows pass without being "
            f"resolved."
        )

    # Bound 2: steady-state safety. This is the one that governs normal
    # operation -- what the services ACTUALLY use must leave real headroom,
    # independent of how generous the caps are. MEASURED from the cgroups, never
    # declared; see the module docstring for why the declared version had to go.
    #
    # Off-box there is nothing to measure, so this bound is SKIPPED and says so.
    # A silent skip here would be the worse of the two options by far: a CI run
    # printing nothing about the bound is indistinguishable from one that
    # checked it and was satisfied.
    max_ss = float(spec["max_steady_state_fraction"])
    warn_fraction = warn_fraction_of(spec)
    ss_over = False
    ss_mb = 0
    ws_mb = 0
    sampled = None
    ws_unknown: list[str] = []
    unmeasurable: list[str] = []
    censored: list[str] = []
    service_units = [s["unit"] for s in spec["services"]]
    measured_units = [unit for unit in service_units if unit not in verified_pauses]
    if installed:
        ss_mb, unmeasurable, censored = steady_state_mb(measured_units, warn_fraction)
        # THE BOUND IS EVALUATED ON THE WORKING SET, not on the total charge
        # (Brian ruling 2026-08-16, alpha-engine-config-I7449, option (c)).
        # `memory.current` counts reclaimable page cache, which the kernel
        # returns under pressure by design and which therefore cannot exhaust
        # the box — 375 MB of the warm 1795 MB reading that day was cache. The
        # charge is still measured and still printed; it is no longer what the
        # invariant keys on. budget.yaml's constant was re-derived in the same
        # change (0.60 -> 0.50) so the switch did not loosen the bound.
        assert snapshot is not None
        sampled = snapshot.admission_working_set_bytes
        if sampled is None:
            breaches.append("two complete admission samples are required to evaluate steady state (T1-8)")
        else:
            ws_mb = sampled // MIB
            ss_over = sampled > int(ram_mb * MIB * max_ss)
        ws_unknown = [unit for unit, row in snapshot.rows.items()
                      if row.classification == "application" and row.working_set_bytes is None]
        for unit in censored:
            hygiene.append(
                censored_observation(unit, warn_fraction) or f"{unit}: censored"
            )
        # Reported after the censored units and never for the same unit — the
        # two conditions are mutually exclusive by construction (`peak >= high`
        # versus `peak < high`), so a unit appears in at most one list.
        for unit in measured_units:
            approaching = approaching_the_cap(unit, warn_fraction)
            if approaching:
                hygiene.append(approaching)
        # The other direction. Reported at hygiene severity like the rest of
        # the observation checks — a cap that is too LARGE breaks nothing today,
        # it only makes the box read as full while it is not.
        for unit in measured_units:
            slack = over_provisioned(unit, unit_uptime_days(unit))
            if slack:
                hygiene.append(slack)
        if unmeasurable:
            hygiene.append(
                "steady state measured over "
                f"{len(service_units) - len(unmeasurable)} of {len(service_units)} units -- no "
                f"cgroup for: {', '.join(unmeasurable)}. The sum below "
                f"understates by whatever those are using. (A unit that is not "
                f"running is reported by box_health.sh's service check, not "
                f"here.)"
            )

    # Bound 3: batch headroom (policy §4.3 + §4's batch-job rule). A timer job
    # allocates ON TOP of whatever the long-running services are already holding,
    # so the bound is not "does it fit in RAM" but "does it fit in what is LEFT".
    #
    # Summed rather than maxed: the worst case is every timer firing at once, and
    # the cheap direction to be wrong in is the one where a batch peak cannot
    # evict a user-facing service. Conservative for disjoint schedules, and
    # deliberately so.
    #
    # Installed mode only -- it is measured against the live steady state, and a
    # declared substitute for that is what this file removed on 2026-07-29.
    tj_mb = sum(parse_bytes(t["memory_max"]) for t in timer_jobs) // 1024**2 if timer_jobs else 0
    capacity: BatchCapacity | None = None
    if _checks_batch(spec, snapshot):
        assert snapshot is not None
        capacity = batch_capacity(spec, snapshot, ram_mb)
        # An unknown live one-shot is already a `release cap unknown` breach above.
        duplicate = {_unknown_oneshot(unit) for unit in release.unknown}
        breaches.extend(message for message in capacity.findings
                        if message not in snapshot.findings and message not in duplicate)

    if not args.quiet or over or ss_over or breaches or hygiene:
        label = "installed" if installed else "declared"
        print(f"memory budget ({label}): RAM {ram_mb} MB, reserve {reserve:.0%}, "
              f"ceiling {ceiling_mb} MB, max overcommit {max_ratio:.2f}x "
              f"(= {allowed_mb} MB)")
        for unit, b in sorted(rows, key=lambda r: -r[1]):
            suffix = " (declared off, observed 0 MiB)" if unit in verified_pauses else ""
            print(f"  {unit:<28} {b // 1024**2:>5} MB{suffix}")
        if not count_release:
            for unit, cap in sorted(release_caps.items(), key=lambda r: -r[1]):
                print(f"  [release] {unit:<18} {cap // 1024**2:>5} MB  "
                      f"summed on-box against the box's RAM")
        if snapshot is None:
            for unit in live_rows:
                print(f"  [release] {unit:<18}    -- MB  live mode: its loaded cap is read "
                      f"and reserved on-box")
        for unit, cap in sorted(release.oneshot.items(), key=lambda r: -r[1]):
            print(f"  [release one-shot] {unit:<18} {cap // 1024**2:>5} MB  reserved in batch headroom")
        cap_verdict = "OVER" if over else "within declared overcommit"
        if not over and snapshot is not None and (snapshot.findings or snapshot.admission_findings):
            cap_verdict = "unproven, incomplete admission coverage"
        print(f"  {'TOTAL (caps)':<28} {total_mb:>5} MB  "
              f"{ratio:.2f}x ceiling ({cap_verdict})")
        if installed:
            # THE BOUND LINE NAMES ITS OWN BASIS. Whoever reads this next has
            # to know which of the two totals the limit applies to without
            # opening the source — the change of basis is invisible otherwise,
            # and a percentage against an unnamed quantity is how the wrong
            # number gets quoted in the next incident.
            #
            # "unproven" rather than "ok" whenever the reading is impaired: a
            # bound whose input is incomplete is not satisfied, and the word
            # has to say so. `ws_unknown` is the impairment that matters for
            # THIS bound; a censored charge no longer affects it, but it is
            # still carried because the charge line below is still printed.
            impaired = bool(snapshot.findings or unmeasurable or sampled is None)
            verdict = "OVER" if ss_over else ("unproven" if impaired else "ok")
            note = (f", {len(ws_unknown)} unit(s) unreadable"
                    if ws_unknown else "")
            if sampled is None:
                print("  TOTAL (working set)          unknown (incomplete admission samples)")
            else:
                print(f"  {'TOTAL (working set)':<28} {ws_mb:>5} MB  "
                      f"{ws_mb / ram_mb:.0%} of RAM "
                      f"({verdict}, limit {max_ss:.0%} — THIS is the bound; "
                      f"sampled disjoint cgroup anon + swap{note})")
            # The total charge, still measured and still printed. It is what
            # the caps themselves enforce against, so it stays legible — it is
            # simply no longer what the invariant keys on, because it counts
            # reclaimable page cache the kernel gives back under pressure.
            #
            # NOT A SUPERSET OF THE LINE ABOVE, and the label must not imply
            # containment either way. Measured within an hour of the subtotal
            # first shipping: charge 1373 MB, working set 1377 MB —
            # `memory.current` does not charge swapped-out pages, so anon +
            # swap can legitimately exceed it on a box that swaps.
            cache_mb = "unknown" if impaired else str(ss_mb - (snapshot.known_application_bytes // MIB - swap_total_mb(measured_units))) + " MB"
            floor_note = " (FLOOR: a censored unit understates it)" if censored else ""
            print(f"  {'TOTAL (charge)':<28} {ss_mb:>5} MB  "
                  f"{ss_mb / ram_mb:.0%} of RAM "
                  f"(memory.current, of which {cache_mb} is reclaimable "
                  f"page cache; not bounded{floor_note})")
        else:
            print(f"  {'TOTAL (steady state)':<28} {'--':>5}     "
                  f"not evaluable off-box (measured from cgroups by "
                  f"box_health.sh --installed; limit {max_ss:.0%})")
        if uses_batch_profile and capacity is not None:
            assert snapshot is not None
            for unit, group in sorted(snapshot.batch_groups.items()):
                print(f"  [batch] {unit:<20} {_group_detail(group)}")
            print(f"  {'TOTAL (batch slice reserves)':<28} "
                  f"{_optional_mib(capacity.reserved_mib, 1)}")
            print(f"  {'TOTAL (batch caps)':<28} {_optional_mib(capacity.required_bytes)} "
                  f"vs {_optional_mib(capacity.headroom_bytes)} headroom")
        elif timer_jobs:
            for t in sorted(timer_jobs, key=lambda t: -parse_bytes(t["memory_max"])):
                print(f"  [timer] {t['unit']:<20} {parse_bytes(t['memory_max']) // 1024**2:>5} MB")
            if capacity is not None:
                print(f"  {'TOTAL (timer job caps)':<28} {_optional_mib(capacity.required_bytes)} "
                      f"vs {_optional_mib(capacity.headroom_bytes)} headroom")
            else:
                print(f"  {'TOTAL (timer job caps)':<28} {tj_mb:>5} MB  "
                      f"headroom not evaluable off-box")

    for p in breaches:
        print(f"BREACH: {p}", file=sys.stderr)
    for p in hygiene:
        print(f"HYGIENE: {p}", file=sys.stderr)

    if over:
        print(f"BREACH: aggregate MemoryMax {total_mb} MB is {ratio:.2f}x the "
              f"{ceiling_mb} MB ceiling, above the declared "
              f"max_overcommit_ratio {max_ratio:.2f}x. Either lower a cap, raise "
              f"the ratio WITH a written rationale, or move a service off this "
              f"box (policy T1-1 / decision framework section 4).", file=sys.stderr)
    if ss_over:
        # CITE T1-8, NOT E3 (alpha-engine-config-I7803).
        #
        # This line used to end "the box is genuinely too small for what it
        # runs (policy T1-7 / exit trigger E3)". E3's predicate is sustained
        # MemAvailable < 250 MB and its successor is a t3.large resize that
        # T1-7 itself prices at ~$30/month of new, entirely uncovered spend.
        # Measured 2026-08-20 at the moment this line printed: working set 56%
        # (over the bound) with MemAvailable at 1219 MB -- 4.9x E3's threshold
        # -- zero kernel OOM kills in 14 days and memory.pressure full totalling
        # 1.97 s across 15.4 h. A headroom finding was announcing an exit
        # condition. T1-8 now states this bound in
        # shared-application-host-policy.md as a section 5 remediation, whose
        # remedy is "bring the box back inside its budget", not "end the
        # arrangement".
        #
        # The censoring disclosure is IN this line, not only in the HYGIENE
        # line above it: a finding gets copied into an issue without the lines
        # around it, and a floor quoted as a measurement is worse than no
        # number.
        censored_note = (
            f" NOTE: {len(censored)} unit(s) are pinned at their MemoryHigh, so "
            f"this sum is a FLOOR and the true figure is higher by an unknown "
            f"amount -- see the HYGIENE line(s) above for which."
            if censored else ""
        )
        print(f"BREACH: steady-state working set {ws_mb} MB is "
              f"{ws_mb / ram_mb:.0%} of RAM, above the {max_ss:.0%} limit (policy "
              f"T1-8). Anon + swap, so this is memory the kernel cannot reclaim. "
              f"Lower a cap, free memory, or move a service off this box."
              f"{censored_note} This is a headroom invariant, NOT exit trigger "
              f"E3 -- E3 is sustained MemAvailable < 250 MB and is evaluated "
              f"separately.", file=sys.stderr)

    # Published AFTER every finding is collected and BEFORE the exit code is
    # chosen, so the console row carries the same verdict the exit code does.
    # Deliberately unconditional on that verdict: a check that publishes only
    # when it has something to say is indistinguishable, from the console, from
    # a check that has stopped running (observability-policy.md §8.3 --
    # UNREPORTED must never collapse into HEALTHY).
    if args.emit_check:
        aggregate: list[str] = list(breaches)
        if over:
            aggregate.append(
                f"aggregate MemoryMax {total_mb} MB is {ratio:.2f}x the "
                f"{ceiling_mb} MB ceiling (max {max_ratio:.2f}x)")
        if ss_over:
            aggregate.append(
                f"steady-state working set {ws_mb} MB is {ws_mb / ram_mb:.0%} of "
                f"RAM (limit {max_ss:.0%}, anon + swap)")
        emit_headroom_check(
            spec, aggregate, hygiene, dry_run=args.dry_run, pauses=verified_pauses,
            batch_groups=snapshot.batch_groups if snapshot is not None else None, batch=capacity if uses_batch_profile else None,
        )

    # ── the machine-readable half, for box_health.sh's alert text ───────────
    #
    # One line, last, on stderr — where every other finding this check emits
    # already goes, and which box_health.sh captures with 2>&1. Printed
    # WHENEVER there is a finding, on both the breach and the hygiene path, so
    # the two alert strings can name what was found instead of pointing at this
    # journal. The human-readable detail above is unchanged.
    verdict_lines: list[str] = list(breaches) + list(hygiene)
    if over:
        verdict_lines.append("aggregate MemoryMax over the ceiling")
    if ss_over:
        verdict_lines.append("steady-state working set over the bound")
    if verdict_lines:
        print(f"box-health-categories: {category_summary(verdict_lines)}",
              file=sys.stderr)

    if over or ss_over or breaches:
        return 1
    return 2 if hygiene else 0


if __name__ == "__main__":
    sys.exit(main())
