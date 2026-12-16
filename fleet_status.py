"""
fleet_status.py — pure status-resolution logic for the Fleet Status console page.

Composes the fleet's existing status planes into per-component dots:

  🟢 green  — actively running right now (continuous service online, or a
              scheduled pipeline mid-execution)
  🟡 yellow — should be live/fresh right now but is stalled (grace-period,
              stale heartbeat, SSM ping lost, overdue scheduled start)
  🔴 red    — expected and offline / failed / missing past SLA
  ⚪ gray   — not currently active: off-hours/weekend/holiday, a scheduled
              pipeline idle between runs (last cycle complete, not due yet),
              or no signal available; shows last-known state

Scheduled pipelines are event-driven, not continuous services — idle is
their normal 99%-of-the-time state, so a completed-and-idle pipeline reads
⚪ (like an off-hours continuous service), not 🟢. 🟢 is reserved for an
actual live execution. Only a genuine SLA disruption (overdue start,
partial/failed cycle) escalates to 🟡/🔴 — never idle-after-success.

The status planes composed here (independent-freshness-as-authority,
config#1724 — self-reported health is enrichment, never the authority):

  1. AWS control plane      — EC2 instance state + SSM agent PingStatus
                              (the authority for "is the box up").
  2. Step Functions         — live execution projections via
                              ``nousergon_lib.pipeline_status`` (page 25's
                              substrate) + artifact-completion verdicts.
  3. Freshness monitor      — ``_freshness_monitor/heartbeat.json`` +
                              ``check_results.json`` (15-min independent
                              artifact probes against ARTIFACT_REGISTRY SLAs).
  4. Producer heartbeats    — daemon ``intraday/nav.json`` 60s writes,
                              groom run artifacts + in-progress marker.
  5. Module self-reports    — ``health/{module}.json`` (enrichment row).

This module is PURE: no streamlit, no boto3, no clock reads — the loader
(``loaders/fleet_status_loader.py``) gathers a :class:`FleetInputs` snapshot
and everything here is a deterministic function of it, so the full
green/yellow/red/gray matrix is unit-testable with a frozen ``now``
(``tests/test_fleet_status.py``).

Schedule expectations are anchored the same way the fleet's crons are:
fixed-UTC anchors for the EventBridge-cron-driven windows (pre-open SF at
12:45 UTC), exchange-local (America/New_York) for market-hours windows so
DST never skews the daemon expectation.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, time as dtime, timedelta, timezone
from typing import Any, cast, Optional, TYPE_CHECKING
from zoneinfo import ZoneInfo

if TYPE_CHECKING:  # pragma: no cover - typing only (see _pipeline_spec)
    from loaders.fleet_status_loader import PipelineSpec

from nousergon_lib.pipeline_status.roles import (
    ALL_ROLES,
    EXERCISE_ROLES,
    RECOVERY_ROLES,
)

_ET = ZoneInfo("America/New_York")

# Dot states (severity-ordered for rollups: red > yellow > gray > green).
GREEN = "green"
YELLOW = "yellow"
RED = "red"
GRAY = "gray"

_DOT_ICONS = {GREEN: "🟢", YELLOW: "🟡", RED: "🔴", GRAY: "⚪"}
_DOT_SEVERITY = {RED: 3, YELLOW: 2, GRAY: 1, GREEN: 0}

# Component groups, in render order.
GROUP_INFRA = "Infrastructure (continuous)"
GROUP_PIPELINES = "Pipelines (scheduled)"
GROUP_JOBS = "Jobs & Agents"
GROUP_DATA = "Data & Artifacts"
GROUP_ORDER = (GROUP_INFRA, GROUP_PIPELINES, GROUP_JOBS, GROUP_DATA)

# ── Schedule anchors ────────────────────────────────────────────────────────
# Pre-open SF EventBridge cron: 12:45 UTC Mon–Fri (fixed UTC by design).
PREOPEN_CRON_UTC = dtime(12, 45)
# Weekly SF EventBridge cron: Sat 09:00 UTC.
WEEKLY_CRON_UTC = dtime(9, 0)
# Grace after a cron fires before "hasn't started" turns yellow.
CRON_START_GRACE = timedelta(minutes=15)
# Trading instance is expected up from the pre-open cron (+boot grace)
# until ~75 min after market close (EOD SF stops it).
INSTANCE_STOP_LAG = timedelta(minutes=75)
# Daemon heartbeat (intraday/nav.json is rewritten every ~60 s poll):
# stale past this within market hours ⇒ stalled.
DAEMON_STALE_S = 300.0
# Daemon expectation starts a little after the open (first poll settles).
DAEMON_OPEN_GRACE = timedelta(minutes=5)
# Post-close pipeline expected complete by close + this.
POSTCLOSE_DUE_LAG = timedelta(hours=2)
# The post-close RECONCILE machine (nousergon-data-PR1996) has no cron of its
# own: alpha-engine-eod-backstop starts it when ne-data-collection-eod reaches
# a terminal state (cron'd 18:15 ET; the workloads the reconcile reads finish
# by 20:55 ET worst case), and a 02:15 UTC TUE-SAT backstop starts it if that
# event never fires. So it is overdue only once the backstop has had its
# chance: close + 6h30m is 02:30 UTC after a 16:00 EDT close (20:00 UTC) —
# 15 min past the backstop — and 03:30 UTC in winter. Anchored to the most
# recently COMPLETED session, like the exercise row, because the start
# routinely crosses midnight UTC.
RECONCILE_START_DUE_LAG = timedelta(hours=6, minutes=30)
# The daily exercise run is LAUNCHED by the reconcile machine's tail since the
# post-close split (nousergon-data-PR1996; before it, by postclose's last
# state), so it can only be overdue once the reconcile is past due plus a
# margin for the reconcile run's own duration (config#5489).
EXERCISE_LAUNCH_MARGIN = timedelta(hours=2)
# Freshness-monitor Lambda runs every 15 min.
FRESHNESS_HEARTBEAT_STALE_S = 25 * 60.0
FRESHNESS_HEARTBEAT_DEAD_S = 60 * 60.0
# Groom cadence is 3×/day (2 Sonnet low/mid + 1 Sonnet high) — recency tiers.
GROOM_MARKER_STALE = timedelta(hours=4)
GROOM_IDLE_OK = timedelta(hours=10)
GROOM_IDLE_WARN = timedelta(hours=30)
# Watch-dispatch canary drill (config#2223): a weekly synthetic drill
# (EventBridge Scheduler → the two spot-dispatcher Lambdas, Wed 15:00/15:30
# UTC) exercises the dispatch pipe end-to-end — Lambda IAM, scoped
# RunInstances, SSM, bootstrap start — and writes
# ``consolidated/{saturday_sf_watch,ci_watch}/_canary/{date}.json`` on
# success. Unlike the last-fired date (which cannot distinguish "healthy
# idle" from "silently broken idle"), a missed canary is a REAL "should have
# run and didn't" signal: one missed weekly run (>8 d) ⇒ YELLOW; two
# consecutive misses (>15 d) ⇒ RED; no heartbeat at all once the canary is
# due to have run ⇒ RED.
CANARY_STALE = timedelta(days=8)
CANARY_DEAD = timedelta(days=15)
# First moment a heartbeat MUST exist. The canary shipped with config#2223
# (2026-07-11) but its Scheduler rules are operator-applied and the drills
# fire Wednesdays — this anchor allows a full apply-plus-first-Wednesday
# window before "never reported" escalates to RED (before it: GRAY note, not
# a false alarm on a not-yet-applied schedule).
CANARY_EXPECTED_FROM_UTC = datetime(2026, 7, 23, tzinfo=timezone.utc)

# Recovery-overlay ``pipeline_role`` values (config#3085): ad-hoc executions
# that complete the CURRENT cadence cycle after its scheduled run failed —
# ``watch-rerun`` is ``scripts/weekly_sf_rerun.py``'s mechanical weekly-SF
# recovery helper's own role; ``recovery`` is the general operator/agent
# ad-hoc convention (nousergon-data Option-D taxonomy: "weekly / daily / eod
# (cron-triggered cadence) + shell-run / smoke / recovery / backfill /
# operator-replay (ad-hoc)"). Deliberately excludes ``smoke``/``shell-run``/
# ``backfill``/``operator-replay`` — never cycle-completing overlays (the
# original Option-D motivation).
#
# NOTE: the Saturday-SF-watch dispatcher's "fast-path rerun" (config#1900/
# #2953, ``infrastructure/lambdas/saturday-sf-watch-dispatcher/index.py``)
# is NOT a distinct ``pipeline_role`` — verified live: it starts the rerun
# with ``input=describe_resp["input"]``, i.e. it reuses the FAILED
# execution's own input verbatim, so ``pipeline_role`` stays whatever the
# cadence role already was. Only the execution NAME is tagged, with the
# ``fast-path-rerun-`` prefix — so it's detected via
# :func:`_is_recovery_execution`'s name check below, not membership here.
# Vocabulary is the shared nousergon_lib.pipeline_status.roles contract
# (config#13867); this module keeps its historical names as aliases.
RECOVERY_PIPELINE_ROLES: frozenset[str] = cast("frozenset[str]", RECOVERY_ROLES)

# Execution-name prefix for the Saturday-SF-watch dispatcher's own
# deterministic fast-path rerun (see NOTE above) — the one recovery overlay
# that can't be told apart from a first-try cadence run by role alone.
FAST_PATH_RERUN_NAME_PREFIX = "fast-path-rerun-"

# The daily EXERCISE run (config#5489, Brian ruling 2026-07-29):
# ``LaunchWeeklyExerciseRun`` (on ne-postclose-reconcile since
# nousergon-data-PR1996, on ne-postclose before it) fires the FULL weekly pipeline
# after every trading day's postclose with ``pipeline_role="exercise"``, so
# the pipeline gets ~5 iteration cycles a week instead of 1 while its bugs
# are worked out (measured: 11 of the last 60 executions reached a
# successful terminal state).
#
# Deliberately NOT a member of RECOVERY_PIPELINE_ROLES: an exercise run is
# a debugging cycle, never the week's belief refresh, so it must never mark
# the Saturday cadence cycle COMPLETE — a Tuesday exercise success masking
# a failed Saturday cadence run is exactly the "silence read as health"
# failure this taxonomy exists to prevent. It gets its OWN component row
# instead (``pipeline_weekly_exercise``), and the cadence row carries a
# cross-reference note so a live exercise run is never invisible. Same
# posture the sf-watch dispatcher already takes on the repair side
# (config#5502 caps its dispatch ceiling for exercise runs).
EXERCISE_PIPELINE_ROLES: frozenset[str] = cast("frozenset[str]", EXERCISE_ROLES)

# Every ``pipeline_role`` the fleet's producers are known to mint — the
# shared ``ALL_ROLES`` (cadence + recovery + exercise + ad-hoc).
# This is a TOTAL CLASSIFIER, not decoration: :func:`resolve_pipeline_role_coverage`
# turns a role outside this set into a visible YELLOW row rather than the
# silent staleness that shipped on 2026-07-29, when ``exercise`` was minted
# in nousergon-data and no dashboard consumer knew about it — the weekly row
# went on reporting a 4-day-old FAILED cadence run while an exercise run was
# executing (config#5590). The vocabulary now comes from the shared
# nousergon_lib contract (config#5592 / #13867); this row stays the detector
# for a producer minting a role outside it.
KNOWN_PIPELINE_ROLES: frozenset[str] = cast("frozenset[str]", ALL_ROLES)


@dataclass(frozen=True)
class PipelineSnapshot:
    """Condensed projection of one Step Function's most recent run.

    ``status`` is the lib RunStatus name ("RUNNING"/"SUCCEEDED"/"FAILED"/
    "NOT_RUN") or a loader-level outcome ("NO_EXECUTIONS"/"UNAVAILABLE").
    ``verdict`` is the artifact-completion CycleVerdict ("COMPLETE"/
    "PARTIAL"/"FAILED"/"SKIPPED"/"RUNNING"/"NOT_RUN") — the honest cycle
    judgment (config#727: a run that wrote every artifact but tripped a
    terminal Catch still reports SF FAILED; SKIPPED is a declared no-op
    terminal, e.g. a THU/FRI WeeklyRunDaySkip — alpha-engine-config-I8069).
    ``role`` is the resolved execution's
    ``pipeline_role`` (e.g. "weekly" for a first-try cadence run, or a
    ``RECOVERY_PIPELINE_ROLES`` member when the dot reflects a recovery
    overlay that completed/is completing the cycle — config#3085).
    ``execution_name`` backs the fast-path-rerun name-prefix check (role
    alone can't distinguish it — see the module-level NOTE above).
    """

    status: str
    verdict: Optional[str] = None
    started_at: Optional[datetime] = None
    stopped_at: Optional[datetime] = None
    current_state: Optional[str] = None
    error: Optional[str] = None
    role: Optional[str] = None
    execution_name: Optional[str] = None


def _is_recovery_execution(snap: "PipelineSnapshot") -> bool:
    """True when the resolved execution is a recovery overlay, not the
    cadence run itself — either a ``RECOVERY_PIPELINE_ROLES`` role, or a
    fast-path rerun identified by its execution-name prefix (config#3085)."""
    if snap.role in RECOVERY_PIPELINE_ROLES:
        return True
    return bool(
        snap.execution_name
        and snap.execution_name.startswith(FAST_PATH_RERUN_NAME_PREFIX)
    )


def _recovery_label(snap: "PipelineSnapshot") -> str:
    """Human-readable tag for a recovery execution's reason string."""
    if snap.role in RECOVERY_PIPELINE_ROLES:
        return snap.role
    return "fast-path rerun"


@dataclass(frozen=True)
class GroomSnapshot:
    """Groomer state: the in-progress marker (written at run start by
    ``groom_driver.py``, finalized at run end) + the newest run artifact.
    ``marker`` is None when absent OR when the driver predates the marker
    (consumers must tolerate absence — recency tiers then decide)."""

    marker_started_at: Optional[datetime] = None
    marker_tier: Optional[str] = None
    marker_model: Optional[str] = None
    last_run_start: Optional[datetime] = None
    last_stop_reason: Optional[str] = None
    last_model: Optional[str] = None
    # Independent control-plane signal: a running alpha-engine-groom-spot
    # EC2 instance. Covers runs the marker can't — a run launched on
    # pre-marker driver code, or a driver that died before finalizing.
    spot_running: bool = False
    spot_launched_at: Optional[datetime] = None


@dataclass(frozen=True)
class ModuleHealthRow:
    """One health/{module}.json self-report (enrichment plane).

    ``stale_after_hrs`` is the module's own expected cadence/SLA (from
    ``nousergon_lib.health.DASHBOARD_HEALTH_MODULES``) — the resolver
    checks ``age_hrs`` against it independently of the self-reported
    ``status``, per config#1724 (self-report is enrichment, never
    authority): a writer that died silently still has its last "ok" stamp
    sitting in S3 forever, so staleness must be caught even when the
    module never told us anything was wrong.
    """

    module: str
    status: str  # ok | degraded | failed | unknown
    age_hrs: Optional[float] = None
    error: Optional[str] = None
    stale_after_hrs: Optional[float] = None


@dataclass(frozen=True)
class FleetInputs:
    """Everything the resolver needs, gathered by the loader in one pass."""

    now: datetime  # tz-aware UTC
    is_trading_day: bool
    # AWS control plane (None fields ⇒ that probe was unavailable).
    ec2_available: bool = True
    ec2_error: Optional[str] = None
    trading_instance_state: Optional[str] = None  # running|stopped|...
    trading_instance_ping: Optional[str] = None  # Online|ConnectionLost|...
    # Local box services.
    live_service_ok: Optional[bool] = None  # None ⇒ probe n/a (off-box dev)
    # Daemon heartbeat: age (s) of intraday/nav.json; None ⇒ artifact absent.
    intraday_nav_age_s: Optional[float] = None
    # Pipelines keyed weekly|weekly_exercise|preopen|postclose|
    # postclose_reconcile.
    pipelines: dict = field(default_factory=dict)
    # (state_machine, role, started_at_iso) for each recent execution whose
    # ``pipeline_role`` is a non-empty value OUTSIDE KNOWN_PIPELINE_ROLES.
    # Empty is the healthy state; a non-empty tuple means a producer minted
    # a role no consumer here classifies, so a pipeline row may be pinned to
    # an older run than what actually ran (config#5590).
    unrecognized_roles: tuple = ()
    # Close (UTC) of the most recently COMPLETED trading session — the anchor
    # the postclose-chained exercise run's deadline hangs off (config#5489).
    # None ⇒ the loader could not resolve one; the expectation degrades to
    # "not expected" rather than guessing.
    prev_session_close_utc: Optional[datetime] = None
    # Fleet check results (ops/checks/<id>/latest.json), already
    # staleness-interpreted by loaders.fleet_checks_loader. Empty tuple
    # means the probe did not run; see resolve_fleet_checks.
    check_envelopes: tuple = ()
    # Freshness monitor artifacts (raw JSON dicts).
    heartbeat: Optional[dict] = None
    check_results: Optional[dict] = None
    groom: GroomSnapshot = field(default_factory=GroomSnapshot)
    module_health: tuple = ()  # tuple[ModuleHealthRow, ...]
    # Fleet-SF Watch / Fleet CI Watch (config#1227/#1593) — failure-driven
    # dispatch agents, not continuous services: idle is the healthy steady
    # state (see resolve_sf_watch/resolve_ci_watch). last_date/n_events come
    # from the newest ``consolidated/{saturday_sf_watch,ci_watch}/{date}.json``
    # watch-log; alert is the title of an open P1 "dispatch failed to
    # launch" issue (sf-watch.yml's own failure reporting) — None when the
    # dispatch mechanism itself hasn't been caught broken.
    sf_watch_last_date: Optional[str] = None
    sf_watch_last_n_events: int = 0
    sf_watch_alert: Optional[str] = None
    ci_watch_last_date: Optional[str] = None
    ci_watch_last_n_events: int = 0
    ci_watch_alert: Optional[str] = None
    # Live repair box — the "is it working RIGHT NOW" signal. A running EC2
    # spot instance tagged as the watch's repair box, independent of any S3
    # watch-log artifact (same posture as GroomSnapshot.spot_running): covers
    # a charter mid-run before any event is written — on 2026-07-11 two
    # operator re-fires wrote NO canonical watch-log, so these dots showed
    # idle while a box was actively repairing the weekly SF.
    sf_watch_box_running: bool = False
    sf_watch_box_launched_at: Optional[str] = None
    ci_watch_box_running: bool = False
    ci_watch_box_launched_at: Optional[str] = None
    # Canary drill heartbeat age (config#2223) — hours since the newest
    # ``consolidated/{saturday_sf_watch,ci_watch}/_canary/{date}.json``
    # drill_at. None ⇒ no heartbeat artifact exists (yet): RED once
    # CANARY_EXPECTED_FROM_UTC has passed, benign before it.
    sf_watch_canary_age_hrs: Optional[float] = None
    ci_watch_canary_age_hrs: Optional[float] = None


@dataclass(frozen=True)
class ComponentStatus:
    component_id: str
    label: str
    group: str
    dot: str  # GREEN | YELLOW | RED | GRAY
    reason: str
    last_activity_utc: Optional[datetime] = None
    detail: tuple = ()  # tuple[dict, ...] — rows for the expander
    deep_link: Optional[str] = None  # console slug, e.g. "pipeline-status"

    @property
    def icon(self) -> str:
        return _DOT_ICONS.get(self.dot, "⚪")


# component_id -> one-line reason a row has no deep_link. Every resolver
# that never sets deep_link on any of its branches MUST be listed here
# (config#3207) — the chokepoint test
# (test_fleet_status_page.py::TestDeepLinkTargets.
# test_every_row_has_a_deep_link_or_a_documented_exemption) fails a row
# that is neither in this registry nor carrying a deep_link that resolves
# in views/48_Fleet_Status.py's _URL_BY_SLUG. This forces the same
# conscious PR-time call ARTIFACT_REGISTRY.yaml's mandatory run_calendar
# field forces for a new continuous artifact — a new/changed resolver
# branch can no longer silently ship with deep_link=None.
NO_DEEP_LINK_TARGETS: dict[str, str] = {
    "console_service": "self-referential — this page rendering IS the probe",
    "live_service": "no dedicated status page for the public live site yet",
    "trading_instance": "no dedicated EC2-instance detail page yet",
    "ci_watch": "no dedicated console detail page yet (see resolve_ci_watch)",
    "module_self_reports": "aggregates all modules; no single-target detail page",
}


# ── Time helpers (pure; all take/return tz-aware UTC) ───────────────────────


def _utc_today_at(now: datetime, t: dtime) -> datetime:
    return datetime.combine(now.date(), t, tzinfo=timezone.utc)


def market_hours_utc(now: datetime) -> tuple[datetime, datetime]:
    """Today's NYSE regular session (09:30–16:00 America/New_York) as UTC.

    Computed exchange-local so DST never skews it. Does NOT model early
    closes (half-days show a benign gray hour, not a false red).
    """
    local = now.astimezone(_ET).date()
    open_et = datetime.combine(local, dtime(9, 30), tzinfo=_ET)
    close_et = datetime.combine(local, dtime(16, 0), tzinfo=_ET)
    return open_et.astimezone(timezone.utc), close_et.astimezone(timezone.utc)


def trading_instance_window(now: datetime) -> tuple[datetime, datetime]:
    """Window in which the trading instance is expected UP on a trading day:
    pre-open cron + boot grace → market close + EOD stop lag."""
    _, close_utc = market_hours_utc(now)
    start = _utc_today_at(now, PREOPEN_CRON_UTC) + CRON_START_GRACE
    return start, close_utc + INSTANCE_STOP_LAG


def daemon_window(now: datetime) -> tuple[datetime, datetime]:
    """Window in which the daemon heartbeat is expected fresh."""
    open_utc, close_utc = market_hours_utc(now)
    return open_utc + DAEMON_OPEN_GRACE, close_utc + timedelta(minutes=5)


def _ago(now: datetime, then: Optional[datetime]) -> str:
    if then is None:
        return "never"
    s = max(0.0, (now - then).total_seconds())
    if s < 90:
        return f"{s:.0f}s ago"
    if s < 5400:
        return f"{s / 60:.0f} min ago"
    if s < 172800:
        return f"{s / 3600:.1f} h ago"
    return f"{s / 86400:.1f} d ago"


def _parse_iso_utc(raw: Any) -> Optional[datetime]:  # pyright: ignore[reportExplicitAny] -- raw JSON field value from an S3 artifact
    if not raw or not isinstance(raw, str):
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


# ── Per-component resolvers ─────────────────────────────────────────────────


def resolve_trading_instance(inp: FleetInputs) -> ComponentStatus:
    # No dedicated EC2-instance detail page yet — see NO_DEEP_LINK_TARGETS.
    cid, label = "trading_instance", "Trading instance (EC2)"
    start, end = trading_instance_window(inp.now)
    expected = inp.is_trading_day and start <= inp.now <= end

    if not inp.ec2_available:
        return ComponentStatus(
            cid, label, GROUP_INFRA,
            YELLOW if expected else GRAY,
            f"EC2 status unavailable — {inp.ec2_error or 'unknown error'}",
        )

    state = inp.trading_instance_state or "unknown"
    ping = inp.trading_instance_ping
    if state == "running":
        if ping and ping != "Online":
            return ComponentStatus(
                cid, label, GROUP_INFRA, YELLOW,
                f"instance running but SSM agent {ping} — box may be wedged",
            )
        note = "" if expected else " (outside scheduled trading window)"
        ping_note = "SSM agent Online" if ping == "Online" else "SSM ping unknown"
        return ComponentStatus(
            cid, label, GROUP_INFRA, GREEN, f"online — {ping_note}{note}",
        )
    if expected:
        return ComponentStatus(
            cid, label, GROUP_INFRA, RED,
            f"instance {state} during the trading window "
            f"(expected up {start.strftime('%H:%M')}–{end.strftime('%H:%M')} UTC)",
        )
    return ComponentStatus(
        cid, label, GROUP_INFRA, GRAY,
        f"{state} — outside trading window"
        + ("" if inp.is_trading_day else " (market closed today)"),
    )


def resolve_daemon(inp: FleetInputs) -> ComponentStatus:
    cid, label = "trading_daemon", "Intraday daemon"
    start, end = daemon_window(inp.now)
    expected = inp.is_trading_day and start <= inp.now <= end
    age = inp.intraday_nav_age_s
    last = (
        inp.now - timedelta(seconds=age) if age is not None else None
    )

    if expected:
        if age is None:
            return ComponentStatus(
                cid, label, GROUP_INFRA, RED,
                "no intraday heartbeat artifact (intraday/nav.json) during market hours",
                deep_link="pipeline-status",
            )
        if age <= DAEMON_STALE_S:
            return ComponentStatus(
                cid, label, GROUP_INFRA, GREEN,
                f"heartbeat {_ago(inp.now, last)}", last, deep_link="pipeline-status",
            )
        # Stale within the session: heartbeat from THIS session ⇒ stalled
        # (yellow); a heartbeat that predates today's open ⇒ the daemon
        # never came up this session (red).
        if last is not None and last < start:
            return ComponentStatus(
                cid, label, GROUP_INFRA, RED,
                f"no heartbeat this session — last {_ago(inp.now, last)}", last,
                deep_link="pipeline-status",
            )
        return ComponentStatus(
            cid, label, GROUP_INFRA, YELLOW,
            f"stalled — heartbeat {_ago(inp.now, last)} "
            f"(expected ≤{DAEMON_STALE_S / 60:.0f} min during market hours)",
            last, deep_link="pipeline-status",
        )
    return ComponentStatus(
        cid, label, GROUP_INFRA, GRAY,
        f"market closed — last heartbeat {_ago(inp.now, last)}", last,
        deep_link="pipeline-status",
    )


def resolve_console_service(inp: FleetInputs) -> ComponentStatus:
    # Self-evident: this page rendering IS the console service being up —
    # no deep_link (nothing to navigate TO; see NO_DEEP_LINK_TARGETS).
    return ComponentStatus(
        "console_service", "Console (dashboard.service)", GROUP_INFRA,
        GREEN, "serving this page",
    )


def resolve_live_service(inp: FleetInputs) -> ComponentStatus:
    # No dedicated status page for the public live site yet — see
    # NO_DEEP_LINK_TARGETS.
    cid, label = "live_service", "Public live site (nous-ergon-live)"
    if inp.live_service_ok is None:
        return ComponentStatus(
            cid, label, GROUP_INFRA, GRAY, "probe n/a (not running on the dashboard box)",
        )
    if inp.live_service_ok:
        return ComponentStatus(cid, label, GROUP_INFRA, GREEN, "health probe OK")
    return ComponentStatus(
        cid, label, GROUP_INFRA, RED, "health probe failed — service down or unhealthy",
    )


def _pipeline_expectation(key: str, inp: FleetInputs) -> tuple[bool, Optional[datetime]]:
    """(expected_to_have_started_today, due_at_utc) for a pipeline."""
    now = inp.now
    if key == "weekly":
        if now.weekday() != 5:  # Saturday
            return False, None
        due = _utc_today_at(now, WEEKLY_CRON_UTC) + CRON_START_GRACE
        return now >= due, due
    if key == "preopen":
        if not inp.is_trading_day:
            return False, None
        due = _utc_today_at(now, PREOPEN_CRON_UTC) + CRON_START_GRACE
        return now >= due, due
    if key == "postclose":
        if not inp.is_trading_day:
            return False, None
        _, close_utc = market_hours_utc(now)
        due = close_utc + POSTCLOSE_DUE_LAG
        return now >= due, due
    if key == "postclose_reconcile":
        # Event-started, with a 02:15 UTC backstop (see
        # RECONCILE_START_DUE_LAG): anchored to the last COMPLETED session,
        # because its start crosses midnight UTC. ``None`` degrades to
        # not-expected, as for the exercise row below.
        if inp.prev_session_close_utc is None:
            return False, None
        due = inp.prev_session_close_utc + RECONCILE_START_DUE_LAG
        return now >= due, due
    if key == "weekly_exercise":
        # Chained off the END of the reconcile machine (config#5489; the
        # post-close machine's end before nousergon-data-PR1996) rather than
        # a cron, so its deadline is the reconcile's own due plus a run
        # margin —
        # anchored to the most recently COMPLETED session, not to "today".
        # Anchoring on today's close would put the deadline at or past
        # midnight UTC, and the same-UTC-day "did it run" comparison then
        # rolls over before the deadline is ever reached: the detector
        # would have an EMPTY window and could never fire. ``None`` (the
        # loader could not resolve a previous session) degrades to
        # not-expected — never a false alarm on unknown calendar state.
        if inp.prev_session_close_utc is None:
            return False, None
        due = (
            inp.prev_session_close_utc
            + RECONCILE_START_DUE_LAG
            + EXERCISE_LAUNCH_MARGIN
        )
        return now >= due, due
    return False, None


# ── Pipeline facts: ONE home ────────────────────────────────────────────────
# The label, the human cadence string, and the dot a FAILED cycle earns are
# declared exactly once, on the loader's ``PipelineSpec`` for each row
# (``loaders.fleet_status_loader.PIPELINES``), alongside the state machine
# and role filter that same row reads. Restating any of them here would be a
# fact with two homes: the page would render a label or cadence the loader no
# longer backs, and nothing would flag the drift — equality assertions only
# catch the copies someone remembered to compare. The loader imports this
# module (for RED/YELLOW, the snapshot dataclass and the shared role
# vocabulary), so these accessors read through to it lazily rather than
# importing it at module scope, which would be circular.


def _pipeline_spec(key: str) -> "PipelineSpec":
    """The single :class:`loaders.fleet_status_loader.PipelineSpec` for ``key``.

    Resolved lazily (see above). Raises KeyError for an unknown key exactly
    as the dict lookup it replaces did — an unregistered row is a bug, not
    something to render under a guessed label.
    """
    from loaders.fleet_status_loader import PIPELINES

    return PIPELINES[key]


def _exercise_cross_reference(inp: FleetInputs) -> str:
    """Suffix for the weekly CADENCE row naming the exercise run when it is
    live or newer than the cadence run.

    Without this the console reads as "nothing has happened since the last
    cadence failure" while a full pipeline run is executing — the exact
    confusion hit on 2026-07-29 (config#5590)."""
    snap = inp.pipelines.get("weekly_exercise")
    if snap is None or snap.status in ("NO_EXECUTIONS", "UNAVAILABLE"):
        return ""
    if snap.status == "RUNNING":
        state = f" at {snap.current_state}" if snap.current_state else ""
        return (
            f" — a daily EXERCISE run is RUNNING{state} "
            f"(started {_ago(inp.now, snap.started_at)}); see its own row"
        )
    cadence = inp.pipelines.get("weekly")
    cadence_at = cadence.started_at if cadence else None
    if (
        snap.started_at is not None
        and cadence_at is not None
        and snap.started_at <= cadence_at
    ):
        return ""
    verdict = snap.verdict or snap.status
    return (
        f" — newer daily EXERCISE run {verdict} "
        f"({_ago(inp.now, snap.stopped_at or snap.started_at)}); see its own row"
    )


def resolve_pipeline(key: str, inp: FleetInputs) -> ComponentStatus:
    """Cadence/exercise row for one pipeline.

    The weekly CADENCE row is post-processed with an exercise
    cross-reference (config#5590) — the exercise run never displaces the
    cadence verdict, but it must never be invisible from it either."""
    status = _resolve_pipeline(key, inp)
    if key != "weekly":
        return status
    note = _exercise_cross_reference(inp)
    if not note:
        return status
    return replace(status, reason=f"{status.reason}{note}")


def _resolve_pipeline(key: str, inp: FleetInputs) -> ComponentStatus:
    cid = f"pipeline_{key}"
    spec = _pipeline_spec(key)
    label = spec.label
    cadence = spec.cadence
    snap: Optional[PipelineSnapshot] = inp.pipelines.get(key)

    if snap is None or snap.status == "UNAVAILABLE":
        err = (snap.error if snap else None) or "no data"
        return ComponentStatus(
            cid, label, GROUP_PIPELINES, YELLOW,
            f"Step Function status unavailable — {err}", deep_link="pipeline-status",
        )
    if snap.status == "NO_EXECUTIONS":
        return ComponentStatus(
            cid, label, GROUP_PIPELINES, GRAY, f"no executions yet ({cadence})",
            deep_link="pipeline-status",
        )
    if snap.status == "RUNNING":
        state_note = f" — {snap.current_state}" if snap.current_state else ""
        role_note = " (recovery)" if _is_recovery_execution(snap) else ""
        return ComponentStatus(
            cid, label, GROUP_PIPELINES, GREEN,
            f"running{role_note}{state_note} (started {_ago(inp.now, snap.started_at)})",
            snap.started_at, deep_link="pipeline-status",
        )

    expected, due = _pipeline_expectation(key, inp)
    if spec.session_anchored:
        # Same anchor as the deadline: "did the run for the session that
        # just closed happen", not "did anything happen today (UTC)".
        ran_today = (
            snap.started_at is not None
            and inp.prev_session_close_utc is not None
            and snap.started_at >= inp.prev_session_close_utc
        )
    else:
        ran_today = (
            snap.started_at is not None and snap.started_at.date() == inp.now.date()
        )
    if expected and not ran_today:
        return ComponentStatus(
            cid, label, GROUP_PIPELINES, YELLOW,
            f"overdue — expected by {due.strftime('%H:%M')} UTC today; "
            f"last run {_ago(inp.now, snap.started_at)} ({cadence})",
            snap.started_at, deep_link="pipeline-status",
        )

    verdict = snap.verdict or ("COMPLETE" if snap.status == "SUCCEEDED" else "FAILED")
    when = _ago(inp.now, snap.stopped_at or snap.started_at)
    if verdict == "SKIPPED":
        # Reached a declared no-op terminal (e.g. a THU/FRI
        # WeeklyRunDaySkip) — correct behaviour, never a cycle, never an
        # alert. Rendered as its own distinct GRAY state, never folded into
        # COMPLETE or FAILED (alpha-engine-config-I8069).
        return ComponentStatus(
            cid, label, GROUP_PIPELINES, GRAY,
            f"skipped — reached a declared no-op terminal ({when}); {cadence}",
            snap.stopped_at or snap.started_at, deep_link="pipeline-status",
        )
    if verdict == "COMPLETE":
        if _is_recovery_execution(snap):
            return ComponentStatus(
                cid, label, GROUP_PIPELINES, GREEN,
                f"recovered ({when}) — completed via {_recovery_label(snap)}",
                snap.stopped_at or snap.started_at, deep_link="pipeline-status",
            )
        return ComponentStatus(
            cid, label, GROUP_PIPELINES, GRAY,
            f"idle — last cycle COMPLETE ({when}); {cadence}",
            snap.stopped_at or snap.started_at, deep_link="pipeline-status",
        )
    if verdict == "PARTIAL":
        return ComponentStatus(
            cid, label, GROUP_PIPELINES, YELLOW,
            f"last cycle PARTIAL — some artifacts missing ({when})",
            snap.stopped_at or snap.started_at, deep_link="pipeline-status",
        )
    return ComponentStatus(
        cid, label, GROUP_PIPELINES, spec.failed_dot,
        f"last cycle FAILED ({when})",
        snap.stopped_at or snap.started_at, deep_link="pipeline-status",
    )


def resolve_pipeline_role_coverage(inp: FleetInputs) -> ComponentStatus:
    """Is every recently-minted ``pipeline_role`` one this module classifies?

    The pipeline rows above resolve by role allow-list, so a role minted by
    a producer repo that no consumer knows about does not read as an error —
    it reads as SILENCE, and the row goes on reporting an older run. That
    shipped live on 2026-07-29: nousergon-data began launching the weekly SF
    with ``pipeline_role="exercise"`` and the weekly row kept reporting a
    4-day-old FAILED cadence run while an exercise run was executing
    (config#5590).

    This row is the total classifier that makes the NEXT one loud. An
    execution with NO role is not a finding — untagged manual runs are
    legitimate and common; only a non-empty role outside
    :data:`KNOWN_PIPELINE_ROLES` counts."""
    cid, label = "pipeline_role_coverage", "Pipeline role vocabulary"
    if not inp.unrecognized_roles:
        return ComponentStatus(
            cid, label, GROUP_PIPELINES, GREEN,
            "every recent execution carries a pipeline_role this console "
            "classifies",
            deep_link="pipeline-status",
        )
    named = ", ".join(
        sorted({f"{role!r} on {sm}" for sm, role, _ in inp.unrecognized_roles})
    )
    return ComponentStatus(
        cid, label, GROUP_PIPELINES, YELLOW,
        f"unrecognized pipeline_role: {named} — a producer minted a role no "
        "row here classifies, so that pipeline's row may be pinned to an "
        "older run than what actually ran",
        deep_link="pipeline-status",
        detail=tuple(
            {"state_machine": sm, "pipeline_role": role, "started_utc": started}
            for sm, role, started in inp.unrecognized_roles
        ),
    )


def resolve_groomer(inp: FleetInputs) -> ComponentStatus:
    """GREEN is reserved for ACTIVELY RUNNING only (Brian's call, 2026-07-08 —
    the prior scheme reused GREEN for both "running now" and "last run recent
    enough," which read as "it's running" when it was actually just idle-but-
    healthy — bit live when a last-run-7.8h-ago tile showed green during an
    unrelated manual test run). Four distinct states:
      GREEN  — a run is executing right now (fresh marker, or a live groom-spot
               instance the marker can't see, e.g. pre-marker driver code).
      GRAY   — idle, but the last run was recent enough to be unremarkable
               (within GROOM_IDLE_OK) — "nothing running, and that's fine."
      YELLOW — idle longer than expected for the 3×/day cadence, but not yet
               alarming (within GROOM_IDLE_WARN).
      RED    — busted: either a dangling in-progress marker with NO live spot
               to explain it (the run almost certainly died without
               finalizing), or idle well past the cadence (> GROOM_IDLE_WARN).
    """
    cid, label = "backlog_groomer", "Backlog groomer"
    g = inp.groom
    if g.marker_started_at is not None:
        marker_age = inp.now - g.marker_started_at
        tier = g.marker_tier or "?"
        model = g.marker_model or "?"
        if marker_age <= GROOM_MARKER_STALE:
            return ComponentStatus(
                cid, label, GROUP_JOBS, GREEN,
                f"running — {tier} tier ({model}), started {_ago(inp.now, g.marker_started_at)}",
                g.marker_started_at, deep_link="backlog-groom",
            )
        if not g.spot_running:
            return ComponentStatus(
                cid, label, GROUP_JOBS, RED,
                f"in-progress marker stale ({_ago(inp.now, g.marker_started_at)}) — "
                "run may have died without finalizing",
                g.marker_started_at, deep_link="backlog-groom",
            )
        # Stale marker but a groom spot is live: the marker is a leftover
        # from an earlier run; the running spot is the fresher truth.
    if g.spot_running:
        return ComponentStatus(
            cid, label, GROUP_JOBS, GREEN,
            "running — groom spot online since "
            f"{_ago(inp.now, g.spot_launched_at)} (no in-progress marker: "
            "pre-marker driver or marker write failed)",
            g.spot_launched_at, deep_link="backlog-groom",
        )
    if g.last_run_start is None:
        return ComponentStatus(
            cid, label, GROUP_JOBS, GRAY, "no groom run artifacts found",
            deep_link="backlog-groom",
        )
    idle = inp.now - g.last_run_start
    stop = f" ({g.last_stop_reason})" if g.last_stop_reason else ""
    if idle <= GROOM_IDLE_OK:
        return ComponentStatus(
            cid, label, GROUP_JOBS, GRAY,
            f"idle — last run {_ago(inp.now, g.last_run_start)}{stop}",
            g.last_run_start, deep_link="backlog-groom",
        )
    if idle <= GROOM_IDLE_WARN:
        return ComponentStatus(
            cid, label, GROUP_JOBS, YELLOW,
            f"last run {_ago(inp.now, g.last_run_start)} (cadence is 3×/day)",
            g.last_run_start, deep_link="backlog-groom",
        )
    return ComponentStatus(
        cid, label, GROUP_JOBS, RED,
        f"last run {_ago(inp.now, g.last_run_start)} (cadence is 3×/day)",
        g.last_run_start, deep_link="backlog-groom",
    )


def resolve_freshness_monitor(inp: FleetInputs) -> ComponentStatus:
    cid, label = "freshness_monitor", "Freshness monitor (Lambda)"
    hb = inp.heartbeat
    if not hb:
        return ComponentStatus(
            cid, label, GROUP_DATA, RED,
            "no heartbeat artifact (_freshness_monitor/heartbeat.json)",
            deep_link="artifact-freshness",
        )
    last_run = _parse_iso_utc(hb.get("last_run"))
    if last_run is None:
        return ComponentStatus(
            cid, label, GROUP_DATA, YELLOW, "heartbeat has no parseable last_run",
            deep_link="artifact-freshness",
        )
    age = (inp.now - last_run).total_seconds()
    mode = "alerts live" if hb.get("alerts_enabled") else "observe"
    if age <= FRESHNESS_HEARTBEAT_STALE_S:
        return ComponentStatus(
            cid, label, GROUP_DATA, GREEN,
            f"last sweep {_ago(inp.now, last_run)} ({mode})", last_run,
            deep_link="artifact-freshness",
        )
    if age <= FRESHNESS_HEARTBEAT_DEAD_S:
        return ComponentStatus(
            cid, label, GROUP_DATA, YELLOW,
            f"heartbeat aging — last sweep {_ago(inp.now, last_run)} "
            "(cadence 15 min)", last_run, deep_link="artifact-freshness",
        )
    return ComponentStatus(
        cid, label, GROUP_DATA, RED,
        f"monitor down — last sweep {_ago(inp.now, last_run)}", last_run,
        deep_link="artifact-freshness",
    )


def resolve_artifact_freshness(inp: FleetInputs) -> ComponentStatus:
    cid, label = "artifact_freshness", "Artifact freshness (fleet SLAs)"
    cr = inp.check_results
    if not cr or not isinstance(cr.get("results"), list):
        return ComponentStatus(
            cid, label, GROUP_DATA, GRAY, "no check_results artifact",
            deep_link="artifact-freshness",
        )
    results = cr["results"]
    bad_states = {"stale", "missing", "probe_failed"}
    not_fresh = [r for r in results if r.get("state") != "fresh"]
    critical_bad = [
        r for r in not_fresh
        if r.get("state") in bad_states and r.get("severity") == "critical"
    ]
    warning_bad = [r for r in not_fresh if r.get("state") in bad_states and r not in critical_bad]
    grace = [r for r in not_fresh if r.get("state") == "grace_period"]
    detail = tuple(
        {
            "artifact": r.get("artifact_id"),
            "state": r.get("state"),
            "severity": r.get("severity"),
            "owner": r.get("owner_repo"),
            "reason": (r.get("reason") or "")[:120],
        }
        for r in not_fresh
    )
    n = len(results)
    when = _parse_iso_utc(cr.get("run_at"))
    if critical_bad:
        return ComponentStatus(
            cid, label, GROUP_DATA, RED,
            f"{len(critical_bad)} critical artifact(s) past SLA "
            f"({len(not_fresh)}/{n} not fresh)",
            when, detail, deep_link="artifact-freshness",
        )
    if warning_bad or grace:
        return ComponentStatus(
            cid, label, GROUP_DATA, YELLOW,
            f"{len(warning_bad)} warning past SLA, {len(grace)} in grace "
            f"({n - len(not_fresh)}/{n} fresh)",
            when, detail, deep_link="artifact-freshness",
        )
    return ComponentStatus(
        cid, label, GROUP_DATA, GREEN, f"{n}/{n} artifacts fresh", when,
        deep_link="artifact-freshness",
    )


def resolve_module_self_reports(inp: FleetInputs) -> ComponentStatus:
    # Aggregates every module's health/*.json in one row — no single
    # per-module detail page to deep_link to. See NO_DEEP_LINK_TARGETS.
    cid, label = "module_self_reports", "Module self-reports (health/*.json)"
    rows = inp.module_health
    if not rows:
        return ComponentStatus(cid, label, GROUP_DATA, GRAY, "no health artifacts")
    failed = [r for r in rows if r.status == "failed"]
    # Independent staleness check (config#1724: self-report is enrichment,
    # never authority) — a module that stopped running keeps its last "ok"
    # stamp forever; flag it as stale even though status still says fine.
    stale = [
        r for r in rows
        if r not in failed
        and r.stale_after_hrs is not None
        and r.age_hrs is not None
        and r.age_hrs > r.stale_after_hrs
    ]
    warn = [
        r for r in rows
        if r not in failed and r not in stale and r.status in ("degraded", "unknown")
    ]
    detail = tuple(
        {"module": r.module, "status": r.status,
         "age_hrs": None if r.age_hrs is None else round(r.age_hrs, 1),
         "stale_after_hrs": r.stale_after_hrs,
         "error": (r.error or "")[:120]}
        for r in rows
    )
    if failed:
        names = ", ".join(r.module for r in failed)
        return ComponentStatus(
            cid, label, GROUP_DATA, RED, f"failed: {names}", None, detail,
        )
    if stale:
        names = ", ".join(
            f"{r.module} ({r.age_hrs:.0f}h, SLA {r.stale_after_hrs:.0f}h)"
            for r in stale
        )
        return ComponentStatus(
            cid, label, GROUP_DATA, YELLOW,
            f"stale past SLA despite self-reported status: {names}", None, detail,
        )
    if warn:
        names = ", ".join(r.module for r in warn)
        return ComponentStatus(
            cid, label, GROUP_DATA, YELLOW, f"degraded/unknown: {names}", None, detail,
        )
    return ComponentStatus(
        cid, label, GROUP_DATA, GREEN, f"all {len(rows)} modules ok", None, detail,
    )


def _canary_escalation(age_hrs: Optional[float], now: datetime) -> Optional[tuple[str, str]]:
    """(dot, sentence) when the weekly canary drill (config#2223) demands
    escalation, else None (healthy heartbeat, or none expected yet). This is
    the "should have run and didn't" signal the last-fired display can't
    provide — see the CANARY_* constants for the tier rationale."""
    if age_hrs is None:
        if now >= CANARY_EXPECTED_FROM_UTC:
            return (
                RED,
                "canary drill has NEVER reported (weekly drill, config#2223) — "
                "the dispatch pipe is unverified and may be silently broken",
            )
        return None
    age = timedelta(hours=age_hrs)
    if age > CANARY_DEAD:
        return (
            RED,
            f"canary drill missed twice — last heartbeat {age_hrs / 24:.1f} d ago "
            "(weekly cadence); the dispatch pipe may be silently broken",
        )
    if age > CANARY_STALE:
        return (
            YELLOW,
            f"canary drill overdue — last heartbeat {age_hrs / 24:.1f} d ago "
            "(weekly cadence)",
        )
    return None


def _canary_detail(age_hrs: Optional[float]) -> tuple:
    """Additive expander row surfacing the canary freshness on EVERY dot
    state — the healthy-idle reason string stays byte-identical (config#2223
    acceptance: additive, not replacing)."""
    if age_hrs is None:
        return ()
    return (
        {
            "canary_last_heartbeat_days": round(age_hrs / 24, 1),
            "canary_cadence": "weekly drill (Wed, config#2223)",
        },
    )


def resolve_sf_watch(inp: FleetInputs) -> ComponentStatus:
    """Saturday SF Watch — fires only on a Saturday SF terminal failure
    (repository_dispatch, config#1227). Idle is the healthy steady state, so
    this is GRAY the vast majority of the time by design. It escalates to
    RED when the dispatch mechanism ITSELF is known to have broken (an open
    P1 issue from sf-watch.yml's own "dispatch failed to launch" failure
    report), and — since config#2223 — to YELLOW/RED when the weekly
    synthetic canary drill stops reporting, the signal that catches a
    SILENT break between real failures."""
    cid, label = "sf_watch", "Saturday SF Watch (resilience agent)"
    canary_detail = _canary_detail(inp.sf_watch_canary_age_hrs)
    # Live repair box outranks everything, including an open dispatch alert —
    # a box actively working IS the answer to "is the watch running right
    # now", and an alert is usually from the same incident it is fixing.
    if inp.sf_watch_box_running:
        since = (f" since {inp.sf_watch_box_launched_at}"
                 if inp.sf_watch_box_launched_at else "")
        return ComponentStatus(
            cid, label, GROUP_JOBS, GREEN,
            f"ACTIVE — repair box live{since}, working a failure now",
            deep_link="saturday-sf-watch",
        )
    if inp.sf_watch_alert:
        return ComponentStatus(
            cid, label, GROUP_JOBS, RED,
            f"dispatch alert open: {inp.sf_watch_alert}",
            detail=canary_detail, deep_link="saturday-sf-watch",
        )
    canary = _canary_escalation(inp.sf_watch_canary_age_hrs, inp.now)
    if canary is not None:
        dot, sentence = canary
        last = (
            f"; last real fire {inp.sf_watch_last_date}"
            if inp.sf_watch_last_date else "; no real fires recorded"
        )
        return ComponentStatus(
            cid, label, GROUP_JOBS, dot, f"{sentence}{last}",
            detail=canary_detail, deep_link="saturday-sf-watch",
        )
    if inp.sf_watch_last_date:
        return ComponentStatus(
            cid, label, GROUP_JOBS, GRAY,
            f"idle — last fired {inp.sf_watch_last_date} "
            f"({inp.sf_watch_last_n_events} event(s)); dispatch-driven, "
            "fires only on a Saturday SF failure",
            detail=canary_detail, deep_link="saturday-sf-watch",
        )
    return ComponentStatus(
        cid, label, GROUP_JOBS, GRAY,
        "no watch events recorded — dispatch-driven, fires only on a "
        "Saturday SF failure",
        detail=canary_detail, deep_link="saturday-sf-watch",
    )


def resolve_ci_watch(inp: FleetInputs) -> ComponentStatus:
    """Fleet CI Watch — fires only on a fleet repo's main-branch CI/deploy
    going red (repository_dispatch, config#1593). Same idle-is-healthy
    posture — and same config#2223 canary escalation — as
    :func:`resolve_sf_watch`; no dedicated console detail page yet, so no
    deep_link."""
    cid, label = "ci_watch", "Fleet CI Watch (resilience agent)"
    canary_detail = _canary_detail(inp.ci_watch_canary_age_hrs)
    # Same live-box-outranks-all posture as resolve_sf_watch.
    if inp.ci_watch_box_running:
        since = (f" since {inp.ci_watch_box_launched_at}"
                 if inp.ci_watch_box_launched_at else "")
        return ComponentStatus(
            cid, label, GROUP_JOBS, GREEN,
            f"ACTIVE — repair box live{since}, working a failure now",
        )
    if inp.ci_watch_alert:
        return ComponentStatus(
            cid, label, GROUP_JOBS, RED,
            f"dispatch alert open: {inp.ci_watch_alert}",
            detail=canary_detail,
        )
    canary = _canary_escalation(inp.ci_watch_canary_age_hrs, inp.now)
    if canary is not None:
        dot, sentence = canary
        last = (
            f"; last real fire {inp.ci_watch_last_date}"
            if inp.ci_watch_last_date else "; no real fires recorded"
        )
        return ComponentStatus(
            cid, label, GROUP_JOBS, dot, f"{sentence}{last}",
            detail=canary_detail,
        )
    if inp.ci_watch_last_date:
        return ComponentStatus(
            cid, label, GROUP_JOBS, GRAY,
            f"idle — last fired {inp.ci_watch_last_date} "
            f"({inp.ci_watch_last_n_events} event(s)); dispatch-driven, "
            "fires only on a fleet main-branch CI/deploy failure",
            detail=canary_detail,
        )
    return ComponentStatus(
        cid, label, GROUP_JOBS, GRAY,
        "no watch events recorded — dispatch-driven, fires only on a "
        "fleet main-branch CI/deploy failure",
        detail=canary_detail,
    )


def resolve_fleet_checks(inp: FleetInputs) -> ComponentStatus:
    """One row for every scheduled check publishing `ops/checks/<id>/latest.json`.

    ONE component, not one per check. Fleet Status is already 13 rows and the
    fleet has a growing number of scheduled checks; a row each would bury the
    infrastructure signals this page exists for. The rollup dot is the worst
    check, and the expander names each one — which is the shape §118 rule 4's
    per-component evidence link is satisfied by here, since each finding
    carries its own deep link.

    A check that STOPPED RUNNING is not healthy. The loader already converts an
    artifact older than ~2.5 cadences into STATUS_STALE regardless of the
    status it last wrote, because the last thing a dying check writes is
    usually "ok" — the same absence-read-as-benign failure that let four
    scheduled workflows sit dark on 2026-07-29 (alpha-engine-config-I5507).
    """
    cid, label = "fleet_checks", "Fleet checks (scheduled)"
    checks = inp.check_envelopes
    if not checks:
        return ComponentStatus(
            cid, label, GROUP_JOBS, GRAY,
            "no check results found under ops/checks/ (probe unavailable, or "
            "no check has published yet)",
            deep_link="fleet-checks",
        )

    bad = [c for c in checks if c.status in ("error", "unreadable")]
    stale = [c for c in checks if c.status == "stale"]
    attention = [c for c in checks if c.status == "attention"]
    newest = max((c.ran_at for c in checks if c.ran_at), default=None)
    detail = tuple(
        {"check": c.label, "status": c.status, "summary": c.summary,
         "ran_at": c.ran_at.strftime("%Y-%m-%d %H:%M UTC") if c.ran_at else "—",
         "findings": len(c.findings), "link": c.deep_link or ""}
        for c in checks
    )

    if bad or stale:
        first = (bad + stale)[0]
        return ComponentStatus(
            cid, label, GROUP_JOBS, RED,
            f"{len(bad) + len(stale)} of {len(checks)} check(s) failing or stale "
            f"— e.g. {first.label}: {first.summary}",
            newest, detail, deep_link="fleet-checks",
        )
    if attention:
        return ComponentStatus(
            cid, label, GROUP_JOBS, YELLOW,
            f"{len(attention)} of {len(checks)} check(s) want attention — "
            f"e.g. {attention[0].label}: {attention[0].summary}",
            newest, detail, deep_link="fleet-checks",
        )
    return ComponentStatus(
        cid, label, GROUP_JOBS, GREEN,
        f"{len(checks)} check(s) green and current", newest, detail,
        deep_link="fleet-checks",
    )


def resolve_fleet(inp: FleetInputs) -> list[ComponentStatus]:
    """All components, in render order (grouped)."""
    return [
        resolve_trading_instance(inp),
        resolve_daemon(inp),
        resolve_console_service(inp),
        resolve_live_service(inp),
        resolve_pipeline("weekly", inp),
        resolve_pipeline("weekly_exercise", inp),
        resolve_pipeline("preopen", inp),
        resolve_pipeline("postclose", inp),
        resolve_pipeline("postclose_reconcile", inp),
        resolve_pipeline_role_coverage(inp),
        resolve_groomer(inp),
        resolve_sf_watch(inp),
        resolve_ci_watch(inp),
        resolve_fleet_checks(inp),
        resolve_freshness_monitor(inp),
        resolve_artifact_freshness(inp),
        resolve_module_self_reports(inp),
    ]


def worst_dot(statuses: list[ComponentStatus]) -> str:
    """Severity rollup for the home-page strip (red > yellow > gray > green)."""
    if not statuses:
        return GRAY
    return max((s.dot for s in statuses), key=lambda d: _DOT_SEVERITY.get(d, 1))
