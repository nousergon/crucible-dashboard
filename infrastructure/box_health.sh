#!/bin/bash
# box_health.sh — lightweight resource + service watchdog for the shared
# dashboard EC2. The box runs ~4 web services
# (3 Streamlit + mnemon on bun) plus nginx on a small instance, so the
# binding constraint is RAM, not CPU. This alerts (deduped) when memory
# runs low or an expected service/port is down. Quiet on success.
#
# Co-resident services it guards (port -> service):
#   5180 nousergon-console-serve.service (console.nousergon.ai v2)
#   8502 nous-ergon-live.service  (live.nousergon.ai)
#   8503 mnemon (bun)             (memory.nousergon.ai)
#   8505 signal.service           (signal.thecyphering.com)
#   8000 metron-api.service       (Metron FastAPI backend, internal)
# (metron-web.service / :3000 retired 2026-07-22 — portfolio.nousergon.ai deprecated,
#  301s to metron.nousergon.ai/dash at the CF edge; metron-dash-web.service on :3003
#  is Metron's sole web process.)
# (robodashboard.service / :8504 decommissioned 2026-06-10 — Metron succeeded it at
#  portfolio.nousergon.ai; robodashboard is now local-only. :8504 was reused by
#  crucible-dash.service on 2026-07-08 after the #354 deploy's port survey missed
#  that :8503 was already held by the mnemon/bun co-tenant — see config#1957,
#  crucible-dashboard#356, config#1972 — and freed again by crucible-dash's own
#  retirement after the 9-D cutover soak, config#1973.)
#
# Confirm-on-retry (2026-06-04): every check is sampled up to RETRY_ATTEMPTS
# times RETRY_DELAY apart, and only problems present in EVERY sample are
# reported. This kills the dominant false-positive class — a single-shot
# `ss -tln` on this busy box intermittently returns a TRUNCATED socket list,
# so a random subset of the five ports went missing for one probe and paged
# even though every service was provably up (root-caused from S3 dedup
# markers: 9 firings in one day, each naming a different random port subset,
# with zero corresponding service restarts). The same retry window also
# absorbs the port gap during a deploy restart. A genuinely-down
# service/port (or a real PATH/tooling regression) stays missing across all
# samples and still pages on the first run. Confirmation adds latency only on
# the non-clean path; the common all-healthy case still exits after one cheap
# sample.
#
# Window sizing (2026-06-18): the window must exceed the SLOWEST guarded
# service's cold-start, or a deploy restart false-pages. The binding constraint
# is metron-api (uvicorn), which takes ~5s from `systemctl restart` to binding
# :8000 ("Application startup complete"). The original 3x2s (~4s) window was
# tuned for Streamlit's ~2s gap and was narrower than uvicorn's cold-start, so a
# manual `systemctl restart metron-api` landing just before a probe paged on
# "port not listening: 8000" even though the service came up seconds later (one
# such false page on 2026-06-18 during a Metron deploy). 4x4s (~12s) clears it
# with margin. Cost is paid only on the non-clean path, once per 10-min tick.
#
# Alerts go through krepis.alerts (SNS alpha-engine-alerts +
# Telegram), which dedups so a persistent problem only pages once per
# window. Installed to /usr/local/bin by install-box-health.sh; scheduled
# by box-health.timer (every 10 min).
set -uo pipefail

# Alerts publish through the DECLARED krepis venv, not through whichever
# checkout happened to carry a krepis (config-I7168).
#
# TWO candidate paths, because three of these scripts are INSTALLED to
# /usr/local/bin and run from there, where no sibling exists. Resolving only
# alongside $BASH_SOURCE is what broke box-health within a minute of deploying
# I7168: `/usr/local/bin/box_health.sh: line 1215: ALERT_PY: unbound variable`,
# every 10 minutes, on the box's primary watchdog. The file was correct; the
# DEPLOY PATH was not, and no amount of reading the file shows that.
#
# The final `:=` is the load-bearing line. Whatever happens above it, ALERT_PY
# is set — an alerting path that cannot start is strictly worse than one on an
# older krepis, and `set -u` turns an unset variable into a dead watchdog.
for _ap in "$(dirname "${BASH_SOURCE[0]}")/alert_py.sh" \
           /home/ec2-user/alpha-engine-dashboard/infrastructure/alert_py.sh; do
    if [ -r "$_ap" ]; then . "$_ap"; break; fi
done
unset _ap
: "${ALERT_PY:=/home/ec2-user/alpha-engine-dashboard/.venv/bin/python}"

# git_sync_state_path (used by check_morning_signal_sync_drift below) —
# same two-candidate resolution as alert_py.sh above and the one
# morning-signal-sync.sh itself uses: this file runs both in place
# (infrastructure/lib/git-sync-lock.sh is a subdir sibling) and installed to
# /usr/local/bin/box_health.sh (install-box-health.sh installs
# git-sync-lock.sh alongside it there, flat). A missing sibling degrades to
# the function being undefined, which the drift check treats as "could not
# check" (a `watchdog:` finding), never as "no drift" — principles.md
# section 7.
for _gsl in "$(dirname "${BASH_SOURCE[0]}")/lib/git-sync-lock.sh" \
            "$(dirname "${BASH_SOURCE[0]}")/git-sync-lock.sh"; do
    if [ -r "$_gsl" ]; then . "$_gsl"; break; fi
done
unset _gsl

ENV_FILE="/home/ec2-user/.alpha-engine.env"
VENV_PY="/home/ec2-user/alpha-engine-dashboard/.venv/bin/python"
MEMORY_BUNDLE_ROOT="/usr/local/lib/box-health-memory"
BUDGET_CHECK="$MEMORY_BUNDLE_ROOT/current/check_memory_budget.py"
# The info tier's console emitter is installed beside this script.
HYGIENE_EMITTER="${HYGIENE_EMITTER:-$(dirname "${BASH_SOURCE[0]}")/emit_box_health_hygiene.py}"

# Load Telegram creds etc. (SNS auth comes from the instance role).
if [ -f "$ENV_FILE" ]; then set -a; . "$ENV_FILE"; set +a; fi
export AWS_REGION="${AWS_REGION:-us-east-1}"
# Self-discover this box's instance id (IMDSv2) for alert context — the box
# identifies itself rather than hardcoding the id. Degrade gracefully.
_imds_tok=$(curl -s --max-time 2 -X PUT "http://169.254.169.254/latest/api/token" -H "X-aws-ec2-metadata-token-ttl-seconds: 60" 2>/dev/null || true)
INSTANCE_ID=$(curl -s --max-time 2 -H "X-aws-ec2-metadata-token: ${_imds_tok}" http://169.254.169.254/latest/meta-data/instance-id 2>/dev/null || echo "dashboard-ec2")

# ── thresholds ──────────────────────────────────────────────────────────
MEM_MIN_MB=150                       # alert if MemAvailable drops below this
DISK_WARN_PCT=80                     # root-disk warn band (page, deduped)
DISK_CRIT_PCT=90                     # root-disk critical band (page, deduped)

# The morning-signal shared checkout, read by check_morning_signal_sync_drift
# below (alpha-engine-config-I8990). Overridable for tests only.
MORNING_SIGNAL_CHECKOUT_DIR="${MORNING_SIGNAL_CHECKOUT_DIR:-/home/ec2-user/morning-signal}"
# How long a recorded sync state may sit unrefreshed before its absence is
# itself news, in minutes. morning-signal.timer fires once daily (04:00 PT)
# and morning-signal-pull.timer once daily (04:55 PT) — either one writes
# the state file on every attempt, success or failure — so a state file
# older than ~36h means neither has run at all, not merely that today's run
# hasn't landed yet.
MORNING_SIGNAL_DRIFT_STATE_STALE_MIN=$((36 * 60))
# A SUCCESSFUL sync's own report is trusted immediately (SYNC_OK=1 means the
# script itself did `git reset --hard origin/main`), but is re-verified
# independently — `git ls-remote`, no local write — once it is old enough
# that a fresh daily sync should already have superseded it. 26h: one missed
# daily cycle (24h) plus margin, still short of the 36h "no timer ran at
# all" threshold above so the two branches do not race each other.
MORNING_SIGNAL_DRIFT_VERIFY_GRACE_MIN=$((26 * 60))

# The Overseer alert-drain's own artifacts, read to detect a drain that is
# SCHEDULED-OFF or hung rather than one that merely died (alpha-engine-
# config-I7858). See check_alert_drain_liveness() below for why this reads
# _control/completed/ rather than SQS depth directly.
OVERSEER_RESEARCH_BUCKET="alpha-engine-research"
# EventBridge fires 4x/day, every 6h (cron(0 4|10|16|22 * * ? *)). Two missed
# cycles plus a generous margin for a long-running drain (charter caps it at
# a 3h watchdog) without false-paging on ONE slow run.
ALERT_DRAIN_MAX_STALENESS_H=14
# The four EventBridge Scheduler schedules whose State distinguishes a drain
# that is DECLARED OFF from one that is hung (alpha-engine-config-I8679, Brian
# ruling 2026-08-26: "i don't want to be paged with box health at all if there
# is no issue"). Read with scheduler:GetSchedule, granted read-only on exactly
# these four ARNs by nous-ergon-ops infrastructure/iam/
# alpha-engine-dashboard-role/alpha-engine-dashboard-alert-drain-schedule-read.json.
ALERT_DRAIN_SCHEDULE_NAMES="alpha-engine-alert-drain-0400utc alpha-engine-alert-drain-1000utc alpha-engine-alert-drain-1600utc alpha-engine-alert-drain-2200utc"
# A pause is a state; a pause this long is a decision the operator owes. The
# console row says so past this bound — it still does not page, because a
# decision owed is Decision-Queue work, not a box-health incident. Mirrors
# PRODUCER_SUPPRESSION_MAX_DAYS in the freshness monitor.
ALERT_DRAIN_PAUSE_REVIEW_DAYS=14
# Service/port coverage comes from the GENERATED manifest, which is rendered
# from infrastructure/systemd/resource-limits/budget.yaml — the box's single
# service registry. Do not hand-edit the arrays here.
#
# This used to be a hand-maintained list and it drifted exactly as you would
# expect: on 2026-07-27 the installed copy listed 8 services, the copy in git
# listed 5, and NEITHER covered nginx — the single ingress for all ten vhosts.
# Six of fourteen services and seven of thirteen ports were unmonitored, and
# the gap presented as GREEN, which is worse than presenting as broken.
# The same validated policy feeds boot-pull, box-health and the memory checker.
PAUSE_POLICY_READABLE=0
for _pause_helper in "$(dirname "${BASH_SOURCE[0]}")/lib/workload-pause.sh" \
                     "$(dirname "${BASH_SOURCE[0]}")/workload-pause.sh"; do
    if [ -r "$_pause_helper" ]; then
        . "$_pause_helper"
        if load_workload_pauses; then PAUSE_POLICY_READABLE=1; fi
        break
    fi
done
unset _pause_helper
if [ "$PAUSE_POLICY_READABLE" -eq 0 ]; then
    # Preserve existing coverage when the helper or policy is unreadable.
    declare -A WORKLOAD_PAUSE_PORTS=()
    workload_is_paused() { return 1; }
fi

MANIFEST="/etc/alpha-engine/box-services.conf"
# Declared empty BEFORE the source so a manifest rendered by an older
# generator degrades to "no HTTP liveness, reported" rather than aborting the
# whole watchdog on an unset array under `set -u`. Same reasoning covers
# SERVICE_HEALTH_PATH (alpha-engine-config-I10228): a manifest from before
# this map existed leaves it empty, and every unit then probes `/` exactly as
# it always has — never a silent regression to no coverage.
declare -A SERVICE_PORT=()
declare -A SERVICE_HEALTH_PATH=()
# Empty when a manifest from an older generator does not name them. The
# fallback below lists budget.yaml's, as it lists its services and ports.
RELEASE_CAPPED=()
if [ -r "$MANIFEST" ]; then
    # shellcheck source=/dev/null
    . "$MANIFEST"
    MANIFEST_OK=1
else
    # Fall back so a missing manifest degrades to partial monitoring rather
    # than NO monitoring — but say so loudly, because partial coverage that
    # looks total is the exact failure this replaced.
    MANIFEST_OK=0
    SERVICES=(nous-ergon-live.service signal.service \
              metron-api.service metron-dash-web.service crucible-dash-api.service \
              crucible-dash-web.service litellm-proxy.service llm-egress-proxy.service \
              llm-egress-proxy-anthropic.service \
              telos-web.service vires.service mnemon.service nousergon-auth.service \
              nginx.service)
    RELEASE_CAPPED=(ne-native-router.service ne-native-proxy.service ne-native-egress-bridge.service \
                    nous-ergon-gen.service praxis.service praxis-deploy.service praxis-beat.service \
                    nousergon-console-serve.service nousergon-console.service)
    PORTS=(8502 8503 8505 8000 3003 8506 3002 3001 8530 4100 5180 8980 8990 8971 443)
    SERVICE_PORT=(
        [nous-ergon-live.service]=8502 [mnemon.service]=8503 [signal.service]=8505
        [metron-api.service]=8000 [metron-dash-web.service]=3003
        [crucible-dash-api.service]=8506 [crucible-dash-web.service]=3002
        [telos-web.service]=3001 [vires.service]=8530 [nousergon-auth.service]=4100
        [nousergon-console-serve.service]=5180 [litellm-proxy.service]=8980
        [llm-egress-proxy.service]=8990 [llm-egress-proxy-anthropic.service]=8971
        [nginx.service]=443
    )
fi
# Minimum MemoryHigh events in one 10-min tick before throttling is reported.
#
# Not zero. A handful of reclaim events during a deploy restart or a one-off
# request spike is normal and self-corrects; paging on that would recreate the
# noise problem in a new form.
#
# Sized from measurement, not intuition. metron-api's counter stood at 7347 on
# 2026-07-28 — which looks like continuous throttling and is not: sampled every
# 20s for 2 minutes it did not move once, and memory.pressure read 0.00 at
# avg10/avg60/avg300 for both `some` and `full`. All 7347 events were a startup
# burst during worker warm-up (cgroup created 17:24:24 UTC) that ended once the
# service settled. The at-rest rate is ZERO, so 10 events inside a single tick
# is unambiguously a burst rather than background noise.
#
# A restart therefore CAN trip this, and that is intended: a large delta after
# a restart means the cap is still below the service's startup peak — the exact
# condition this alert should surface, and the one being corrected for
# metron-api in budget.yaml (config-I5216). The complementary memory.pressure
# check above fires independently on sustained stall, so a service suffering
# continuously is caught by either.
CGROUP_HIGH_DELTA_MIN=10

# Minimum reclaim stall (memory.pressure `some avg60`, percent) that must
# accompany a throttle burst before it reaches the notification path.
#
# WHY A SECOND CONDITION EXISTS AT ALL. A MemoryHigh event is not damage. It is
# the kernel doing exactly what the soft cap asks: reclaim this cgroup's pages
# rather than let it grow. A service that touches its soft cap, gives pages
# back, and never stalls is operating AS DESIGNED — the cap is a throttle point,
# not a failure point. Measured on 2026-08-11: nousergon-console sat at
# memory.events `high 693` and climbing, with `full avg300=0.05` and 1535 MB
# free on the box. Nothing was degraded; the counter moved every tick; the
# finding published every tick.
#
# Sized from measurement, not intuition, and deliberately placed BETWEEN the
# two populations this box has actually produced:
#
#   0.00-0.05  background reclaim against a tight-but-working cap
#              (metron-api 2026-07-28, nousergon-console 2026-08-11)
#   49-55      a service wedged hard enough that no HTTP request completed
#              (vires 2026-08-03)
#
# 1.0 is 20x the observed no-harm background and 50x below the observed harm,
# so neither population lands near it. The separate `memory pressure:` check
# above still fires at `some avg10 > 10` and still pages at critical — this
# threshold only decides whether a THROTTLE BURST is worth reporting, and it
# cannot make that check quieter.
#
# WHAT THIS DOES NOT SUPPRESS, stated because a gate that hides a real finding
# is worse than the noise it removes: a cap pinned below its service's working
# set is still detected, by check_memory_budget.py's CENSORED reading, which
# renders the unit on the console headroom surface as state `censored` →
# envelope status `attention` on EVERY tick. That is the correct home for "this
# declared cap is wrong": a standing property of the budget, rendered on a
# surface, not an event re-published every ten minutes. This gate removes the
# duplicate on the notification path, not the detection. (config-I6859 was
# found and fixed from exactly that console state.)
CGROUP_STALL_MIN=1.0

# Seconds a service gets to produce an HTTP status line before it counts as
# not answering. Sized from measurement, not intuition: every healthy service
# on this box answered a bare GET in 0.001-0.027s on 2026-08-03, and the
# wedged one did not answer in 20. Three orders of magnitude separate the two
# populations, so 3s sits nowhere near either — it is long enough that a
# cold-start or a GC pause cannot trip it and short enough that a fully dead
# box still finishes its confirmation sweep inside the 10-minute tick
# (worst case 13 units x 3s x RETRY_ATTEMPTS).
HTTP_PROBE_TIMEOUT=3

# Where the previous run's throttle counters live. /var/lib, not /tmp: a
# tmpfiles cleanup mid-window would silently re-baseline and hide throttling.
#
# $STATE_DIRECTORY is exported by systemd from StateDirectory= in the unit,
# which is what makes the directory exist AND be writable by User=ec2-user.
# The literal fallback is for running the script by hand outside systemd.
THROTTLE_STATE_DIR="${STATE_DIRECTORY:-/var/lib/box-health}"
THROTTLE_STATE="${THROTTLE_STATE_DIR}/cgroup-high-counts"

# Which conditions this box has ALREADY ALERTED ON, carried across ticks so a
# condition that ends can emit its terminator (alpha-engine-config-I8105).
#
# WHY A NEW FILE AND NOT THE CONFIRM-ON-RETRY SET. The issue's premise was that
# "the script already keeps the confirmed-problems set across ticks"; measured
# while implementing this, it does not. `confirmed` is intersected across the
# RETRY_ATTEMPTS samples of ONE run and then discarded at exit — there has
# never been any cross-tick memory of what was alerted. Without one, the set
# difference the clear needs has nothing on its left-hand side: every tick
# starts from an empty prior and every condition looks new. So the memory is
# what actually had to be built; the diff is the easy half.
#
# Same /var/lib rationale as THROTTLE_STATE above: a tmpfiles sweep of /tmp
# mid-window would erase the prior, and an erased prior is silently
# indistinguishable from "nothing was alerted", which suppresses every clear
# that was due.
#
# Format: one TAB-separated row per problem LINE —
#   <identity_key>\t<severity>\t<problem line>
# Rows sharing an identity_key were carried by ONE page (the set-derived
# publishes group several findings into one message). The identity key is the
# unit of clearing, not the line: a page's key is derived from the SET it
# carried, so the key surviving means that same page is still standing, and
# the key disappearing means that page's condition is over. That is the same
# identity krepis dedups on, deliberately — a clear keyed on anything else
# would pair to a page nobody sent.
ALERTED_STATE="${THROTTLE_STATE_DIR}/alerted-problems"

RETRY_ATTEMPTS=4                     # samples before a problem is confirmed
RETRY_DELAY=4                        # seconds between confirmation samples (4x4s ~12s window > metron-api ~5s cold-start)

# Resolve `ss` by absolute path once: it lives in /usr/sbin, which the systemd
# unit's PATH does not include, so a bare `ss` is "command not found" under the
# service. The script also sets PATH in the unit, so this is defense in depth.
SS_BIN=""
for cand in /usr/sbin/ss /sbin/ss /usr/bin/ss /bin/ss; do
    [ -x "$cand" ] && { SS_BIN="$cand"; break; }
done

# root_disk_pct — used percent of / as a bare integer (empty on probe failure).
root_disk_pct() {
    df --output=pcent / 2>/dev/null | tail -1 | tr -dc '0-9'
}

# Publish resource gauges to CloudWatch (AlphaEngine/Box) on EVERY tick, healthy
# or not — the paired CW alarm treats MISSING data as breaching, so a box too
# broken to publish (disk full, agent dead, instance stopped) still pages. This
# is the independent channel for the 2026-07-11 class where disk-full killed
# SSM while the instance pinged Online (config#2227).
#
# mem_available_mb left CloudWatch 2026-10-09 (alpha-engine-config-I11792 M1):
# no alarm, dashboard or reader consumed it, and the box's memory story is
# told by check_memory_budget.py and emit_service_memory.sh's record. It is
# still written to the journal every tick by journal_gauge below.
emit_metrics() {
    local disk_pct mem_avail_mb
    disk_pct=$(root_disk_pct)
    mem_avail_mb=$(awk '/^MemAvailable:/{printf "%d", $2/1024}' /proc/meminfo)
    journal_gauge mem_available_mb "${mem_avail_mb:-0}"
    # Swallowed failure mode: transient CW/credential error on a metrics-only
    # publish. The health checks below must still run; the recording surface is
    # the journal line here PLUS the alarm's missing-data breach if it persists.
    aws cloudwatch put-metric-data --namespace "AlphaEngine/Box" \
        --metric-data \
        "MetricName=disk_used_percent,Dimensions=[{Name=InstanceId,Value=${INSTANCE_ID}}],Value=${disk_pct:-0},Unit=Percent" \
        2>&1 | head -1 | sed 's/^/box_health: metric publish failed: /' >&2 || true
}

# These gauges have no CloudWatch readers. Keep their values together in
# the run record, including zero and omission when a probe could not run.
RUN_GAUGES=""
journal_gauge() {
    RUN_GAUGES+=" $1=${2:-0}"
}

# Record section timings in the run record. Milliseconds, integer:
# EPOCHREALTIME (bash 5) without a fork, date where it is absent.
SECTION_TIMINGS=""
_SECTION_NOW=0
_section_now_us() {
    local t="${EPOCHREALTIME:-}"
    if [ -n "$t" ]; then
        _SECTION_NOW="${t//[.,]/}"
    else
        _SECTION_NOW=$(( $(date +%s%N) / 1000 ))
    fi
}
section_start() {
    _section_now_us
    printf -v "_SECTION_T0_${1}" '%s' "$_SECTION_NOW"
}
section_end() {
    local name="$1" timing_file="${2:-}" var="_SECTION_T0_${1}" ms
    [ -n "${!var:-}" ] || return 0
    _section_now_us
    ms=$(( (_SECTION_NOW - ${!var}) / 1000 ))
    if [ -n "$timing_file" ]; then
        printf '%s=%s\n' "$name" "$ms" >> "$timing_file"
    else
        SECTION_TIMINGS="${SECTION_TIMINGS}${name}=${ms} "
    fi
}

# ── batched unit properties (alpha-engine-config-I15519) ───────────────────
#
# The timer checks read four to six properties per enabled timer and per
# triggered service with one `systemctl show` each, on every confirmation
# sample: on a box with ~100 timers that is several hundred systemctl
# processes per sample, up to four samples per run, and it outgrew the
# 120-second budget. unit_props_load reads the same properties for MANY units
# in ONE `systemctl show`, whose output is one blank-line-separated block per
# unit. Blocks are keyed on their own `Id=` line, never on position.
#
# unit_prop UNIT PROP sets UNIT_PROP_VALUE and returns 0 when UNIT's block was
# loaded; it returns 1 when it was not (an alias whose Id differs, a unit
# systemd did not answer for, a fake systemctl in a test), and the caller then
# falls back to its own single-unit `systemctl show`, exactly as before.
declare -A UNIT_PROP=()
UNIT_PROP_VALUE=""
unit_props_load() {
    local units="$1" p out line id="" kv
    shift
    local -a pargs=(-p Id)
    local -a block=()
    for p in "$@"; do pargs+=(-p "$p"); done
    UNIT_PROP=()
    [ -n "${units// /}" ] || return 0
    # shellcheck disable=SC2086 # the unit list is space-separated unit names
    out=$(systemctl show $units "${pargs[@]}" 2>/dev/null) || true
    while IFS= read -r line; do
        if [ -z "$line" ]; then
            if [ -n "$id" ]; then
                UNIT_PROP["${id}|"]=1
                for kv in ${block[@]+"${block[@]}"}; do
                    UNIT_PROP["${id}|${kv%%=*}"]="${kv#*=}"
                done
            fi
            id=""; block=()
            continue
        fi
        case "$line" in Id=*) id="${line#Id=}" ;; esac
        block+=("$line")
    done <<< "${out}"$'\n'
    return 0
}
unit_prop() {
    UNIT_PROP_VALUE=""
    [ -n "${UNIT_PROP["${1}|"]+set}" ] || return 1
    UNIT_PROP_VALUE="${UNIT_PROP["${1}|${2}"]:-}"
    return 0
}

# classify_identity — decide whether ONE unit's User=/Group= makes it
# unstartable. Echoes a problem line if the account cannot be resolved; echoes
# nothing when healthy.
#
# Pure, for the same reason classify_timer is: the interesting case is the one
# that must NOT fire. An unset User= is the overwhelmingly common case (the
# unit inherits root) and is perfectly healthy — a version of this check that
# treated empty as unresolvable would flag most units on the box, get tuned
# down, and end up excluding the class it exists to catch. That is precisely
# the failure mode this check was born from (nous-ergon-ops-I155, the 15th
# instance of guard-filter-excludes-the-class-it-protects), so the empty case
# is asserted explicitly in test_box_health_unit_identity.sh rather than left
# to inspection.
#
#   $1 unit name  $2 field (User|Group)  $3 configured value  $4 resolves (yes|no)
classify_identity() {
    local unit="$1" field="$2" value="$3" resolves="$4"
    [ -z "$value" ] && return 0                 # unset — inherits root; healthy
    [ "$resolves" = "yes" ] && return 0
    echo "unit cannot restart: $unit has $field=$value, which does not resolve"
}

# classify_timer — decide whether ONE enabled timer is dead, from its systemd
# properties alone. Echoes a problem line if it will not fire again; echoes
# nothing when healthy.
#
# A pure function of its arguments (no systemd calls) specifically so the
# classification can be unit-tested against synthetic property blocks — see
# test_box_health_timer_deadman.sh. The predicate this replaced was never
# tested, and shipped a defect that fired on 100% of runs (below).
#
#   $1 unit name  $2 ActiveState  $3 SubState
#   $4 NextElapseUSecRealtime  $5 NextElapseUSecMonotonic
classify_timer() {
    local name="$1" active="$2" sub="$3" next_real="$4" next_mono="$5"

    # An `enabled` timer that is not `active` will not fire again until a
    # reboot or a manual `systemctl start`. This is the EXACT signature of the
    # outage this check exists for: metron-refresh.timer sat `enabled` +
    # `inactive` for two days after its 2026-07-25 OOM kill (config-I4487).
    # Named distinctly from the never-fire-again case below because the remedy
    # differs and is mechanical: `systemctl start <timer>`.
    if [ "$active" != "active" ]; then
        echo "timer enabled but not active (will not fire until reboot): $name"
        return
    fi

    # SubState=running means the timer's OWN triggered service is executing
    # right now. systemd deliberately does not compute a next-elapse while a
    # timer is in that state (NextElapseUSecMonotonic=infinity), and
    # `systemctl list-timers` renders that as `-` in the NEXT column — visually
    # identical to a dead timer.
    #
    # This is why the previous `NEXT == "-"` table heuristic was wrong. It read
    # in-flight as dead, and box_health.sh runs INSIDE box-health.service, so
    # box-health.timer was guaranteed to be mid-trigger at every single sample:
    # 144 of 144 runs over 36h flagged the watchdog's own timer, paging hourly
    # (the dedup window) about a timer that was provably firing on schedule.
    # The same race hits any other timer whose job outlives the confirmation
    # window — so this is a general defect, not a box-health special case, and
    # it is fixed by reading state rather than by excluding one unit.
    if [ "$sub" = "running" ]; then
        return
    fi

    # "No next elapse" is spelled differently per timer kind, and BOTH
    # properties are always present, so neither alone is a sufficient test:
    #   calendar timer  -> Realtime=<timestamp>   Monotonic=0
    #   monotonic timer -> Realtime=(empty)       Monotonic=<timespan>
    #   no next elapse  -> Realtime=(empty)       Monotonic=0 | infinity
    case "$next_mono" in ""|0|infinity) next_mono="" ;; esac
    if [ -z "$next_real" ] && [ -z "$next_mono" ]; then
        echo "timer will never fire again: $name"
    fi
}

# Cache for the once-per-run live start-dependency scan below. Initialised at
# the top level because `set -u` turns an uninitialised accumulator into a dead
# watchdog — the same reason every other accumulator in this file is.
INSTALL_START_DEP_FINDINGS=""
INSTALL_START_DEP_MEASURED=0

# ── Live systemd start-dependency graph (alpha-engine-config-I9062) ─────────
#
# THE MECHANISM, established on 2026-08-28 and not hypothesised
# (alpha-engine-config-I9000). `Requires=<x>.service` in **<x>.timer's**
# `[Unit]` section is a START dependency OF THE TIMER, not a description of what
# the timer triggers. `systemctl enable --now <timer>` in an installer therefore
# enqueues a start job for `<x>.service` too — even when the timer is already
# active and no calendar point has elapsed, because the transaction still
# carries the dependency jobs. On 2026-08-28 an unrelated crucible-dashboard
# deploy thereby ran morning-signal's daily generator, its git pull, and a
# weekly OSS bakeoff that spends real LLM tokens, at 03:00 UTC. Those units
# then failed a legitimate news-digest freshness guard purely because they were
# out of phase, and box-health paged about a failure the system manufactured.
#
# WHY THIS LIVES ON THE BOX AND NOT ONLY IN CI. `crucible-dashboard-PR792`
# fixed the ten timers in this repo and added
# `tests/test_no_install_path_starts_a_scheduled_workload.py`, which models the
# same chain from SOURCE TEXT. That guard names two cases it structurally
# cannot reach, and this function is the half that reaches them:
#
#   * VARIABLE UNIT NAMES. `install-resource-limits.sh` renders its restart set
#     from budget.yaml, so its `systemctl restart "$unit"` carries no literal a
#     parser can follow. Tokens containing `$` are skipped there.
#   * FOREIGN UNITS. Other repos install timers onto this same shared box, and
#     a dependency chain that leaves this repo's unit set cannot be resolved
#     from inside this repo. Measured live 2026-08-28: FOUR of the timers
#     carrying the defect that day — `daily-news.timer`, `ops-config-drift.timer`,
#     `box-timer-health.timer` and `systemd-unit-drift-check.timer` — are not
#     installed by this repo at all, so no crucible-dashboard test can ever see
#     them. That is the same scope limit that hid `litellm-config-reconcile.timer`
#     and `llm-capability-probe.timer` from the dead-man guard on 2026-08-21
#     (alpha-engine-config-I8034).
#
# Live systemd knows the answer for every unit on the box regardless of which
# repo installed it, so the graph is read with `systemctl show` — drop-ins
# already merged — rather than by parsing unit files off disk. Reading files
# would re-create exactly the blindness this function exists to remove: a unit
# that reached the box by a path no repo file describes is invisible to a file
# walk and fully visible to `systemctl show`.
#
# TIER. `notice: `, which classify_problem_severity maps to `info` — the
# console, never the channel. This is a LATENT footgun in a declared
# configuration, not a degraded box: nothing is down, nothing is failing, and
# the harm only materialises the next time an installer runs. Brian's ruling
# 2026-08-26: "i don't want to be paged with box health at all if there is no
# issue", and `warning` is not quiet either — krepis' `disable_notification`
# suppresses the phone push, not the message. The console route is not
# suppression: emit_box_health_hygiene.py publishes this surface on EVERY run
# including clean ones, with each finding's age, and renders a missing artifact
# as `unreadable` rather than `ok`.

# install_may_start_declared — does UNIT declare the PR792 exemption?
# Echoes exactly one of `yes`, `no`, `unknown`.
#
# `X-` keys are ignored by systemd and are NOT surfaced by `systemctl show`, so
# the unit TEXT is what has to be read — `systemctl cat`, which prints the
# fragment followed by every drop-in, i.e. the same merge order the manager
# applied. Reading `/etc/systemd/system/<unit>` directly would miss a drop-in
# and would miss a unit shipped from /usr/lib.
#
# Three properties this is careful about, each of which has a test:
#   * The declaration must be an ASSIGNMENT in `[Unit]`. PR792's units carry a
#     multi-line `# X-InstallMayStart: <reason>` COMMENT immediately above the
#     real key, so a grep for the bare word matches the rationale as readily as
#     the directive — the exact shape that put a scan on a YAML comment on
#     2026-08-27. A key under `[Service]` is likewise not an exemption.
#   * `unknown` is a THIRD answer, never folded into `no`. "This service is not
#     exempt" and "I could not find out whether it is exempt" are different
#     facts and the caller reports them differently.
#   * The exemption is read from the unit, LIVE. The three service names PR792
#     exempted are deliberately not restated anywhere in this file: a second
#     allowlist is a second thing to keep in sync, and the one in the test would
#     win the day they disagreed.
install_may_start_declared() {
    local unit="$1" text section="" line k v
    # A non-zero exit (no such unit) and an empty body are the SAME
    # answer here — "could not read it" — and both become `unknown`.
    text=$(systemctl cat "$unit" 2>/dev/null) || text=""
    if [ -z "$text" ]; then
        echo unknown
        return 0
    fi
    section=""
    while IFS= read -r line; do
        # `systemctl cat` prefixes each fragment with `# /path/to/unit`; those
        # and every other comment are stripped before anything is matched.
        case "$line" in
            \#*|\;*) continue ;;
        esac
        case "$line" in
            \[*\]) section="$line"; continue ;;
        esac
        [ "$section" = "[Unit]" ] || continue
        k="${line%%=*}"
        v="${line#*=}"
        # Trim surrounding whitespace on both halves; systemd tolerates it.
        k="${k#"${k%%[![:space:]]*}"}"; k="${k%"${k##*[![:space:]]}"}"
        v="${v#"${v%%[![:space:]]*}"}"; v="${v%"${v##*[![:space:]]}"}"
        if [ "$k" = "X-InstallMayStart" ] && [ "$v" = "yes" ]; then
            echo yes
            return 0
        fi
    done <<< "$text"
    echo no
}

# classify_install_start_dependency — decide whether ONE timer's live
# dependency set is a footgun. Echoes a problem line, or nothing when healthy.
#
# Pure function of its arguments (no systemd calls), for the same reason
# classify_timer is: the interesting cases are the ones that must NOT fire —
# the `sysinit.target` and `-.mount` edges systemd adds to every timer by
# default, and a service that carries the exemption. A version of this that
# flagged those would be tuned down and end up excluding the class it exists
# to catch.
#
#   $1 timer name   $2 the service the timer triggers (Unit=, or the
#                      same-basename default)
#   $3 the timer's resolved dependency units, space-separated, from
#      `systemctl show -p Requires -p Requisite -p BindsTo -p Wants`
#   $4 the directive those units came from, for the message
#   $5 install_may_start_declared for $2: yes | no | unknown
classify_install_start_dependency() {
    local timer="$1" svc="$2" deps="$3" directive="$4" may_start="$5"
    [ -z "$svc" ] && return 0
    # Word-boundary match on the FULL unit name. A substring test would let
    # `morning-signal.service` match inside `morning-signal-pull.service`.
    case " $deps " in
        *" $svc "*) ;;
        *) return 0 ;;
    esac
    case "$may_start" in
        yes) return 0 ;;
        # Fail loud on the DETECTOR's own failure, and distinguishably: the
        # edge is real but the exemption could not be read, so this run has not
        # measured the finding. `watchdog: ` is the established prefix for the
        # watchdog's own coverage gaps and classifies as `warning`.
        unknown)
            echo "watchdog: cannot read unit text for $svc (start-dependency exemption unverified)"
            return 0
            ;;
    esac
    # STATIC string. snapshot_problems is sampled RETRY_ATTEMPTS times and only
    # lines present in EVERY sample confirm, so nothing that can move between
    # samples may appear here. Unit names and the directive are stable by
    # construction.
    echo "notice: timer start-dependency: $timer declares $directive=$svc — an installer's \`enable --now\` starts it (alpha-engine-config-I9000)"
}

# install_start_dependency_scan — walk the live graph ONCE PER RUN and cache the
# result in INSTALL_START_DEP_FINDINGS / INSTALL_START_DEP_MEASURED.
#
# Once per run, not once per confirmation sample. A systemd dependency graph
# does not flicker inside a 40-second confirmation window, so re-reading it four
# times would buy nothing and cost ~140 extra `systemctl` invocations per tick.
# Caching it also makes the finding DETERMINISTIC across the intersection rather
# than racing it.
#
# The two globals are the whole contract with the caller:
#   INSTALL_START_DEP_MEASURED=1  the graph was read; the findings list — even
#                                 an empty one — is a measurement.
#   INSTALL_START_DEP_MEASURED=0  the graph could NOT be read. The findings list
#                                 then holds a `watchdog: ` line and the count
#                                 gauge is deliberately NOT published, so the
#                                 series goes to missing-data instead of
#                                 reporting a false zero. principles.md §7: a
#                                 component emitting nothing is unobserved, not
#                                 healthy, and `no data` is never green.
install_start_dependency_scan() {
    INSTALL_START_DEP_FINDINGS=""
    INSTALL_START_DEP_MEASURED=0
    local units t props _k _v svc line enabled=""
    local requires requisite bindsto wants
    units=$(systemctl list-unit-files --type=timer --no-legend 2>/dev/null | awk '{print $1}')
    if [ -z "$units" ]; then
        # Same direction as the timer dead-man enumeration above: an empty
        # enumeration is a watchdog malfunction, not a box with no timers.
        INSTALL_START_DEP_FINDINGS="watchdog: cannot read the live systemd start-dependency graph (install-start check did not run)"
        return 0
    fi
    for t in $units; do
        # Bare templates are not schedulable; `systemctl show` returns nothing
        # for them, which would otherwise trip the unreadable guard every run.
        case "$t" in *@.timer) continue ;; esac
        systemctl is-enabled --quiet "$t" 2>/dev/null || continue
        enabled="${enabled}${t} "
    done
    # One `systemctl show` for every enabled timer (alpha-engine-config-I15519);
    # a timer whose block did not come back is read on its own, as before.
    unit_props_load "$enabled" Unit Requires Requisite BindsTo Wants
    for t in $enabled; do
        if unit_prop "$t" Unit; then
            props="Unit=${UNIT_PROP_VALUE}"
            unit_prop "$t" Requires;  props="${props}"$'\n'"Requires=${UNIT_PROP_VALUE}"
            unit_prop "$t" Requisite; props="${props}"$'\n'"Requisite=${UNIT_PROP_VALUE}"
            unit_prop "$t" BindsTo;   props="${props}"$'\n'"BindsTo=${UNIT_PROP_VALUE}"
            unit_prop "$t" Wants;     props="${props}"$'\n'"Wants=${UNIT_PROP_VALUE}"
        else
            props=$(systemctl show "$t" -p Unit -p Requires -p Requisite -p BindsTo -p Wants 2>/dev/null)
        fi
        if [ -z "$props" ]; then
            INSTALL_START_DEP_FINDINGS="${INSTALL_START_DEP_FINDINGS}watchdog: cannot read start-dependencies of $t"$'\n'
            continue
        fi
        # Key-matched, not positional: `systemctl show` makes no ordering
        # guarantee, and a missing key must stay EMPTY rather than silently
        # inheriting its neighbour's value.
        svc=""; requires=""; requisite=""; bindsto=""; wants=""
        while IFS='=' read -r _k _v; do
            case "$_k" in
                Unit)      svc="$_v" ;;
                Requires)  requires="$_v" ;;
                Requisite) requisite="$_v" ;;
                BindsTo)   bindsto="$_v" ;;
                Wants)     wants="$_v" ;;
            esac
        done <<< "$props"
        [ -n "$svc" ] || svc="${t%.timer}.service"
        # One directive at a time so the finding names WHICH key to delete.
        # Wants= is included even though the issue's three are the mandatory
        # ones: a weak dependency enqueues the same start job, it just tolerates
        # the job failing. Measured 2026-08-28 across all 35 enabled timers on
        # this box, every `Wants=` on a timer was empty, so including it adds
        # coverage and no noise.
        for line in "Requires:$requires" "Requisite:$requisite" "BindsTo:$bindsto" "Wants:$wants"; do
            _v="${line#*:}"
            [ -n "$_v" ] || continue
            case " $_v " in *" $svc "*) ;; *) continue ;; esac
            _k=$(classify_install_start_dependency "$t" "$svc" "$_v" "${line%%:*}" \
                    "$(install_may_start_declared "$svc")")
            [ -n "$_k" ] && INSTALL_START_DEP_FINDINGS="${INSTALL_START_DEP_FINDINGS}${_k}"$'\n'
        done
    done
    INSTALL_START_DEP_FINDINGS="${INSTALL_START_DEP_FINDINGS%$'\n'}"
    INSTALL_START_DEP_MEASURED=1
}

# install_start_dependency_problems — replay the cached scan into the problem
# stream. Called from snapshot_problems on every sample; identical every time,
# by construction, so it always survives the confirmation intersection.
install_start_dependency_problems() {
    [ -n "$INSTALL_START_DEP_FINDINGS" ] && printf '%s\n' "$INSTALL_START_DEP_FINDINGS"
    return 0
}

# timer_enablement_scan — which timers the dead-man loop judges, read ONCE per
# run before the confirmation samples (alpha-engine-config-I15519), for the
# same reason install_start_dependency_scan is: snapshot_problems is sampled up
# to RETRY_ATTEMPTS times, and re-running ~100 `systemctl is-enabled` calls per
# sample for a set that cannot change inside a 12-second window was a large
# part of what pushed the run past its 120-second budget.
#
#   TIMER_UNITS_LISTED=0  list-unit-files returned nothing: the loop reports
#                         its enumeration failure exactly as before.
#   ENABLED_TIMER_UNITS   space-terminated: every non-template timer that
#                         `systemctl is-enabled --quiet` accepts.
TIMER_UNITS_LISTED=0
ENABLED_TIMER_UNITS=""
timer_enablement_scan() {
    local units t
    TIMER_UNITS_LISTED=0
    ENABLED_TIMER_UNITS=""
    units=$(systemctl list-unit-files --type=timer --no-legend 2>/dev/null | awk '{print $1}')
    [ -n "$units" ] || return 0
    TIMER_UNITS_LISTED=1
    for t in $units; do
        case "$t" in *@.timer) continue ;; esac
        systemctl is-enabled --quiet "$t" 2>/dev/null || continue
        ENABLED_TIMER_UNITS="${ENABLED_TIMER_UNITS}${t} "
    done
}

# human_age — seconds as a compact age ("45m", "31h", "9d") for alert text.
# A raw second count is unreadable at a glance and the alert is read by a human
# on a phone, not parsed.
#
# Days only past 48h, deliberately. Integer division at a 24h cutoff renders
# BOTH 26h and 31h as "1d", so a genuinely breached alert reads
# "has not run in 1d (budget 1d)" — self-contradictory, and the natural
# reading is that nothing is wrong. Most budgets on this box sit in the
# 26-30h band precisely because they are daily jobs with slack, so that
# collision is the common case, not an edge case. Caught by its own test.
human_age() {
    local s="$1"
    if   [ "$s" -ge 172800 ]; then echo "$((s / 86400))d"
    elif [ "$s" -ge 3600 ];   then echo "$((s / 3600))h"
    elif [ "$s" -ge 60 ];     then echo "$((s / 60))m"
    else echo "${s}s"
    fi
}

# classify_timer_staleness — decide whether ONE timer's JOB is healthy, as
# opposed to whether its SCHEDULE is (that is classify_timer above).
#
# These are genuinely different questions and the box needs both. A timer whose
# service exits non-zero on every single fire — or one whose OnCalendar was
# mis-edited to a far-future date — is `active`, `waiting`, with a perfectly
# valid next elapse. classify_timer calls it healthy, correctly, because the
# scheduler IS healthy. Only execution outcome exposes it. metron-refresh's
# 2026-07-25 OOM kill was caught by the scheduler check purely by luck: it
# happened to also stop the timer (config-I4487, config-I5209).
#
# Pure function of its arguments, same as classify_timer, so the thresholds and
# the edge cases below are unit-testable without systemd.
#
#   $1 unit name          $2 now (epoch seconds)
#   $3 last trigger (epoch seconds, EMPTY if never triggered)
#   $4 max staleness (seconds, EMPTY if no budget.yaml row)
#   $5 triggered service's Result
#   $8 triggered service's ActiveState  $9 the finding this unit carried on the
#      PREVIOUS run, verbatim, or empty
#   ${10} the DRIVER label from timer_failure_driver's closed vocabulary. Passed
#      in rather than derived here so this function stays pure — the journal
#      read is the caller's, and every branch of the vocabulary stays testable
#      without systemd. Empty only if the caller could not run the classifier at
#      all, which is itself reported as `driver=unclassified` rather than as a
#      missing clause: a page that silently drops the field would be
#      indistinguishable from one whose cause happened to be blank.
classify_timer_staleness() {
    local name="$1" now="$2" last="$3" budget="$4" result="$5" age
    local fail_since="${6:-}" next_elapse="${7:-}"
    local active_state="${8:-}" prior_finding="${9:-}" driver="${10:-}"

    # ── A RUN IN FLIGHT MAKES `Result` MEANINGLESS (alpha-engine-config-I8359) ──
    #
    # systemd RESETS `Result` to `success` when a unit starts and only sets the
    # real outcome when it finishes. Measured on i-09b539c844515d549:
    #
    #   BEFORE:  Result=success  ActiveState=inactive    SubState=dead
    #   DURING:  Result=success  ActiveState=activating  SubState=start
    #
    # So a timer that has been failing for days reads as HEALTHY for the whole
    # duration of its next attempt. The finding leaves the confirmed set, and
    # because all four confirm-on-retry samples fall inside that same run, the
    # retry window confirms its ABSENCE rather than catching the flap.
    #
    # What that cost, measured 2026-08-25: `health_problems_unalerted` went
    # 2.0, 2.0, **0.0**, 2.0, 2.0 across five consecutive ticks, and
    # `alpha-engine-dashboard-health-problems` sent an OK email at 18:23:27 UTC
    # for a condition that never ended, returning to ALARM 20 minutes later.
    # The journal for that tick names both keys as `clear DUE`.
    #
    # Until 2026-08-25 the clears could not be delivered at all (the krepis pin
    # lagged the call site, I8105), so the only symptom was the flapping alarm.
    # With the pin restored those clears DO deliver, which turns a silent flap
    # into an affirmative "condition resolved" page for a standing condition.
    # That is why this is corrected rather than tolerated.
    #
    # CARRY, do not re-derive. A run in flight is not evidence of success and
    # not evidence of failure -- it is an absence of evidence, and the honest
    # response is to keep reporting what was last actually measured. Re-emitting
    # the prior line VERBATIM keeps the identity key byte-identical, so nothing
    # clears, the level holds, and the metric does not flap.
    #
    # Self-correcting in the safe direction: the moment the run finishes,
    # `Result` is real again -- success clears the finding on the very next
    # tick, another failure is correctly a NEW page for a NEW run. The only
    # cost of being wrong here is holding a resolved finding for the length of
    # one run; the cost of the opposite was an all-clear for a live condition.
    case "$active_state" in
        activating|active|reloading|deactivating)
            [ -n "$prior_finding" ] && echo "$prior_finding"
            # The staleness half is skipped too: a unit that is running right
            # now is by definition not overdue, and evaluating it against a
            # budget mid-run is the same absence-of-evidence error.
            return 0
            ;;
    esac

    # Execution outcome. FIRST, and before any coverage guard, because it needs
    # NOTHING from budget.yaml: a job can fail promptly and on schedule forever,
    # which is stale by no measure and broken by any.
    #
    # This used to sit BELOW the no-budget guard, which returned early. So a
    # timer installed without a `timers:` row — the exact state a brand-new
    # timer is in — had its outcome check skipped, and the watchdog reported the
    # missing row instead of the failure. Live on 2026-07-29: metron-intraday
    # had failed 48 of 48 runs on an S3 AccessDenied and box_health.sh said only
    # "add a timers: row to budget.yaml". The coverage-hole branch was
    # suppressing the very check it was a hole in — the guard-excludes-the-class-
    # it-protects shape, again, and the reason the ordering here is load-bearing
    # rather than stylistic. Asserted in test_box_health_timer_staleness.sh.
    # `exec-condition` IS NOT A FAILURE (alpha-engine-config-I14071). It is the
    # unit's ExecCondition= exiting 1..254: systemd declining to start the job
    # on purpose because its start condition was false. Measured 2026-11-14 ->
    # 11-20: ~230 of 382 Telegram messages were CRITICAL/RESOLVED pairs for
    # codex-*.timer / deepseek-draft.timer on exactly this result. Only that one
    # literal result is exempt: `exit-code`, `timeout`, `signal`, `core-dump`,
    # `start-limit-hit` and an empty/unknown result all remain real findings.
    if [ -n "$result" ] && [ "$result" != "success" ] && [ "$result" != "exec-condition" ]; then
        # The failing run's OWN timestamp and the timer's next scheduled
        # attempt, both raw systemd calendar strings (stable across ticks --
        # neither changes until the run itself changes). This is what makes a
        # repeat page recognisable as the SAME failing run rather than a new
        # one (alpha-engine-config-I7677). Deliberately NOT a computed
        # relative age ("3h ago"): that would change every 10-min tick, which
        # would defeat both confirm-on-retry stability and the identity-keyed
        # dedup below.
        local detail=""
        # DRIVER FIRST, before the timestamps. It is the only part of this line
        # a reader can act on without leaving the message, and burying it after
        # two calendar strings is how the previous shape read as "something
        # failed, go look" (alpha-engine-config: emit the answer, not the
        # assignment). `unclassified` is emitted rather than omitted when the
        # caller could not run the classifier — an absent field would silently
        # shrink the line and change its bytes, which the confirm-on-retry
        # intersection matches exactly.
        detail="${detail}, driver=${driver:-unclassified}"
        [ -n "$fail_since" ] && detail="${detail}, failing run started ${fail_since}"
        [ -n "$next_elapse" ] && detail="${detail}, next attempt ${next_elapse}"
        echo "timer job failing: $name (last run result=$result${detail})"
    fi

    # No declared budget = the STALENESS half is unmonitored. NAMED, not
    # skipped: a coverage hole that stays quiet is how this class of gap
    # presents as green.
    #
    # `notice:` because of what remains covered without the row. The scheduler
    # check (classify_timer) still sees a timer that stopped firing, and the
    # outcome check above still sees one that fails. What is missing is only the
    # narrow case of a timer that is active, has a valid next elapse, and whose
    # last trigger is nonetheless ancient — a mis-edited OnCalendar. Real, worth
    # fixing, and not a reason to push a phone notification.
    #
    # THE REMEDY NAMES BOTH PATHS (alpha-engine-config-I8034). A timer this repo
    # installs takes a `timers:` row in budget.yaml, which CI already enforces
    # (tests/test_every_installed_timer_has_a_deadman_row.py). A timer installed
    # by nous-ergon-ops, metron or the-cyphering cannot be enforced from here and
    # used to need a second, hand-made edit in this repo that six separate
    # findings show nobody reliably makes -- so it declares
    # `X-DeadManStaleness=` in its own [Unit] section and travels with it.
    # generate-box-manifest.py merges both into TIMER_MAX_STALENESS.
    #
    # Naming only the budget.yaml half sent every reader of this line to the
    # wrong repo, which is most of why the finding kept recurring with a new
    # timer name in it.
    if [ -z "$budget" ]; then
        echo "notice: timer has no dead-man threshold: $name — add X-DeadManStaleness= to its [Unit] section (any repo), or a timers: row to budget.yaml"
        return
    fi

    # Never triggered. Not reportable as stale — there is no baseline to
    # measure from, and a freshly-installed timer is legitimately in this
    # state. Whether it will EVER fire is classify_timer's question, and it
    # answers it. reboot-if-needed.timer sits here in normal operation.
    [ -n "$last" ] || return

    # A non-numeric last-trigger reaching the arithmetic below is fatal under
    # `set -u`: bash evaluates bare words inside $(( )) as variable names, so
    # "Tue 2026-07-28 ..." aborts the ENTIRE snapshot with "Tue: unbound
    # variable" — taking every other check on the box down with it. That is not
    # hypothetical: `systemctl show --timestamp=unix` silently does NOT apply
    # to LastTriggerUSec (verified on systemd 252, 2026-07-28), so the first
    # live run crashed exactly this way. Reported, never evaluated.
    case "$last" in
        ''|*[!0-9]*)
            echo "watchdog: cannot parse timer last-trigger ($last): $name"
            return ;;
    esac

    age=$((now - last))
    # A last-trigger in the future means a clock step, not a healthy timer.
    # Reported rather than silently passed by the `>` comparison below.
    if [ "$age" -lt 0 ]; then
        echo "watchdog: timer last-trigger is in the future (clock skew?): $name"
        return
    fi
    if [ "$age" -gt "$budget" ]; then
        echo "timer has not run in $(human_age "$age") (budget $(human_age "$budget")): $name"
    fi
}

# ── Driver attribution: emit the ANSWER, not the assignment ────────────────
#
# `timer job failing: X (last run result=exit-code)` names the exit CLASS and
# stops. It tells the reader that something failed and hands them the lookup —
# ssh to the box, `journalctl -u X`, read. Every one of those inputs is already
# available to THIS process at the moment the finding is made, so the page was
# asking a human to re-derive what the emitter had in hand.
#
# `timer_failure_driver` closes that: one label from a CLOSED SET, ordered
# MOST-SPECIFIC-FIRST, terminating in an EXPLICIT unattributed branch.
#
# WHY A CLOSED SET AND NOT THE JOURNAL LINE ITSELF. Two constraints meet here.
# The confirm-on-retry intersection (see snapshot_problems' caller) matches
# problem lines BYTE-FOR-BYTE across samples, and the general critical tier
# derives its dedup key from the problem SET — so any substring that moves
# between ticks produces a finding that can never confirm and a page that
# re-keys forever. That is the same reasoning that keeps a computed relative
# age out of these lines (alpha-engine-config-I7677), moved the cgroup
# throttle's "33x/51x/56x" count to the journal (#648), and made the
# alert-drain's staleness text static (I8678). A label drawn from a fixed
# vocabulary satisfies both: it carries the cause AND it is stable for as long
# as the cause is. The variable detail — the actual journal text, the exit
# status — still goes to the journal, on every run, where nothing keys on it.
#
# WHY THE TERMINAL BRANCH IS EXPLICIT. An `elif` chain ending in a plausible
# default ("exited-nonzero", "unknown-error") silently misattributes every case
# nobody anticipated, and reads as an answer. There are TWO terminal outcomes
# here and both are named:
#
#   unattributed-no-journal-record — the unit failed and left NO journal entry.
#       Real, and not rare: morning-signal-bakeoff.service reports
#       `Result=exit-code` with `-- No entries --` over 30 days (measured live
#       2026-08-31). Reporting that as an empty detail would render as a
#       dangling ", driver=" and read as a rendering bug rather than as the
#       genuine finding it is — a unit whose failure left no evidence.
#   unattributed — a journal exists and nothing in the vocabulary matched.
#       The honest answer, and the one whose RATE is the signal: a rising
#       unattributed share means the vocabulary needs a row, which is a
#       question the journal line below can answer without a redeploy.
#
# ORDERING, most specific first:
#   1-5  an EXACT systemd-reserved exit status (216/217/203/200/226). These are
#        unambiguous by definition — systemd assigns them itself, before
#        ExecStart, and no program can return them by accident.
#   6-11 a cause named in the failing run's OWN journal.
#   12-14 the failure MECHANISM (timeout, signal, start-limit), which explains
#        how the attempt ended rather than why. `start-limit-hit` is LAST among
#        the attributed labels deliberately: it is a consequence of earlier
#        failures, so whenever an earlier cause is still visible that cause is
#        the better answer.
#
# oom-killed sits at the very top rather than beside killed-by-signal because
# an OOM kill IS a SIGKILL, and the generic label would swallow it.
#
# Pure function of its arguments — no systemctl, no journalctl, no clock — so
# the whole vocabulary is unit-testable without systemd.
#
#   $1 the service's Result       $2 its ExecMainStatus (numeric, may be empty)
#   $3 the tail of the failing run's journal (may be empty)
timer_failure_driver() {
    local result="${1:-}" status="${2:-}" journal="${3:-}"

    # OOM first: the kernel's own record outranks everything, and systemd
    # reports it as Result=oom-kill only on newer versions — the journal text
    # is the portable half, so both are checked here rather than relying on
    # either alone.
    case "$result" in oom-kill) echo oom-killed; return ;; esac
    case "$journal" in
        *"Out of memory"*|*"oom-kill"*|*"Killed process"*|*"out-of-memory"*)
            echo oom-killed; return ;;
    esac

    # systemd-reserved statuses. Matched EXACTLY, never as a range: a program
    # is free to return 216 for its own reasons, but only when systemd itself
    # failed the unit before ExecStart does the code mean what it says — which
    # is why each of these is paired with a non-success Result by the caller.
    case "$status" in
        216|217) echo identity-unresolvable; return ;;
        203)     echo exec-missing; return ;;
        200)     echo working-directory-missing; return ;;
        226)     echo sandbox-denied; return ;;
    esac

    # Causes named in the run's own journal. Each pattern is deliberately
    # narrow: a broad one ("error", "failed") would match nearly every journal
    # and turn this into the plausible default the terminal branch exists to
    # avoid.
    case "$journal" in
        *"ModuleNotFoundError"*|*"ImportError"*|*"cannot import name"*|*"No module named"*)
            echo import-or-dependency-broken; return ;;
    esac
    case "$journal" in
        *"ExpiredToken"*|*"security token included in the request is expired"*|*"InvalidClientTokenId"*)
            echo credentials-expired; return ;;
    esac
    case "$journal" in
        *"AccessDenied"*|*"Permission denied"*|*"403 Forbidden"*|*"is not authorized to perform"*|*"UnauthorizedOperation"*)
            echo access-denied; return ;;
    esac
    case "$journal" in
        *"No space left on device"*|*"Disk quota exceeded"*)
            echo disk-full; return ;;
    esac
    case "$journal" in
        *"Could not resolve host"*|*"Name or service not known"*|*"Temporary failure in name resolution"*|*"Connection refused"*|*"Network is unreachable"*|*"Connection timed out"*|*"Failed to establish a new connection"*)
            echo upstream-unreachable; return ;;
    esac
    # A git remote a caller could not read: a minted App-installation token
    # that failed to cover the repo, or genuinely does not exist yet. GitHub
    # answers an AUTHORIZATION failure on a private repo with 404 "not found"
    # rather than 403, precisely to avoid confirming the repo exists to a
    # caller it does not trust — so this text is functionally a credential
    # finding wearing a different message than access-denied's, and it needs
    # its own case rather than falling through to `unattributed`.
    #
    # MEASURED 2026-09-07 on i-09b539c844515d549: ops-checkout-freshness.timer
    # failed once (10:00:29 UTC) on exactly this text for `telos-ops` --
    # `git ls-remote origin refs/heads/main` -> "fatal: repository
    # 'https://github.com/nousergon/telos-ops.git/' not found" -- and
    # succeeded again on its very next hourly run with no repo or credential
    # change in between (alpha-engine-config-I10141). The finding correctly
    # confirmed and cleared (timer_failure_episode_key, #827); only the
    # DRIVER was blind to it, so the page named the timer and nothing about
    # why. `does not appear to be a git repository` covers the from-scratch
    # variant `git -C <repo> ls-remote` produces on a working tree whose
    # `.git/config` lost its `[remote "origin"]` stanza mid-read.
    case "$journal" in
        *"repository '"*"' not found"*|*"Could not read from remote repository"*|*"does not appear to be a git repository"*)
            echo git-remote-unreadable; return ;;
    esac
    case "$journal" in
        *"Dependency failed for"*)
            echo dependency-failed; return ;;
    esac

    # Mechanism, not cause. Reached only when nothing above named a reason.
    case "$result" in
        timeout|timeout-abort) echo timed-out; return ;;
        signal|core-dump|watchdog) echo killed-by-signal; return ;;
        start-limit-hit) echo start-limit-hit; return ;;
    esac

    # ── the two terminal branches, both explicit ──────────────────────────────
    # Whitespace-only counts as absent: `journalctl -o cat` on a unit with no
    # entries emits nothing, but a `--since` that lands past every entry can
    # leave a bare newline, and treating that as "a journal we could not
    # attribute" would report the wrong one of the two findings.
    if [ -z "$(printf '%s' "$journal" | tr -d '[:space:]')" ]; then
        echo unattributed-no-journal-record
        return
    fi
    echo unattributed
}

# unmonitored_enabled_services UNIT_DIR COVERED — the coverage self-check's
# candidate list: every enabled, non-oneshot service under UNIT_DIR that is
# neither monitored nor excluded (COVERED is a space-separated list of both),
# as a space-terminated list. Pure over the filesystem and `systemctl` on
# PATH, so a test can point it at a fixture directory and a fake systemctl.
#
# TEMPLATE UNITS (`name@.service`) ARE SKIPPED, AND THEIR INSTANCES ARE
# ENUMERATED INSTEAD (alpha-engine-config-I10629). A template cannot run;
# `systemctl is-enabled` answers `indirect` with exit 0 for one, and
# `systemctl show <template> -p Type` answers EMPTY — not `oneshot` — so the
# plain loop named `ops-config-pull@.service` as an unmonitored enabled
# service on every tick from 2026-09-12. The instances are what execute, so
# an instantiated long-running template is still caught here: they are read
# from `systemctl list-units`, which is where instances exist.
unmonitored_enabled_services() {
    local dir="$1" covered=" ${2:-} " u n inst unmonitored=""
    for u in "$dir"/*.service; do
        [ -e "$u" ] || continue
        n=$(basename "$u")
        case "$n" in
            *@.service)
                # Instances of this template, if any are loaded right now.
                while read -r inst _; do
                    [ -n "$inst" ] || continue
                    case "$covered" in *" $inst "*) continue ;; esac
                    [ "$(systemctl show "$inst" -p Type --value 2>/dev/null)" = "oneshot" ] && continue
                    unmonitored="${unmonitored}${inst} "
                done < <(systemctl list-units --all --plain --no-legend "${n%.service}*.service" 2>/dev/null)
                continue ;;
        esac
        case "$covered" in *" $n "*) continue ;; esac
        systemctl is-enabled --quiet "$n" 2>/dev/null || continue
        [ "$(systemctl show "$n" -p Type --value 2>/dev/null)" = "oneshot" ] && continue
        unmonitored="${unmonitored}${n} "
    done
    printf '%s' "$unmonitored"
}

# release_capped_problem UNIT ACTIVE_STATE UNIT_FILE_STATE
#
# The liveness verdict for one budget.yaml::release_capped unit, pure so it is
# testable without systemd. Those units have no [Install] section and are
# started only by their release gate (activate_gen.py `enable --now`), so
# `inactive` with a static unit file is the gate's intended state, not an outage.
release_capped_problem() {
    local unit="$1" active="$2" file_state="$3"
    case "$active" in
        active|activating|reloading|deactivating) ;;
        failed) echo "service down: $unit (failed; release-capped)" ;;
        *) [ "$file_state" = enabled ] && echo "service down: $unit (enabled but $active; release-capped)" ;;
    esac
    return 0
}

# unit_is_covered UNIT MONITORED_SERVICES COVERED_TIMER_SERVICES
#
# Whether any OTHER check in this script can see this unit at all. Used only by
# the failed-unit backstop below; pure so its answer is testable without
# systemd.
#
# Both lists are space-delimited and matched on whole words — a substring match
# would let `signal.service` cover `morning-signal.service`, which is exactly
# the kind of quiet over-claim a coverage check must not make.
unit_is_covered() {
    local unit="$1" monitored=" ${2:-} " timer_covered=" ${3:-} "
    case "$monitored" in *" $unit "*) echo yes; return ;; esac
    case "$timer_covered" in *" $unit "*) echo yes; return ;; esac
    echo no
}

# timer_failure_line_driver LINE — extracts the `driver=...` token that
# timer_failure_driver already wrote into a "timer job failing: " or "unit
# failed and otherwise unmonitored: " line, so the episode key can be
# cause-aware WITHOUT a second systemctl/journalctl read at publish time.
#
# WHY READ IT BACK OFF THE LINE rather than re-deriving it from a fresh
# systemctl/journalctl call the way the caller does at classification time.
# The same "run in flight at publish time" hazard documented above
# timer_failure_episode_key's call site applies here too: Result and
# ExecMainStatus can have already moved on by the time the episode key is
# computed, seconds to minutes after confirm-on-retry produced this line. The
# line's own `driver=` text is the value that was ACTUALLY published, so
# reading it back is the only way the key and the message it identifies can
# never disagree.
#
# Both line shapes always carry `driver=X` immediately after `result=...`,
# followed by either `, failing run started`, `, next attempt`, or the closing
# `)` — never nothing, because timer_failure_driver's terminal branches
# (`unattributed`, `unattributed-no-journal-record`) are both non-empty by
# design. `unclassified` is the fallback for a line this repo did not
# generate (e.g. a hand-crafted test fixture), not a case this file itself
# ever produces.
#
# Pure string function, testable without systemd.
timer_failure_line_driver() {
    local line="$1" rest
    case "$line" in
        *", driver="*)
            rest="${line#*, driver=}"
            rest="${rest%%,*}"
            rest="${rest%%)*}"
            printf '%s' "$rest"
            ;;
        *) printf 'unclassified' ;;
    esac
}

# timer_failure_line_result LINE / timer_failure_line_started LINE — the same
# read-it-back-off-the-line treatment timer_failure_line_driver already gets
# (alpha-engine-config-I10237), extended to Result and the failing run's own
# timestamp (alpha-engine-config-I10613).
#
# Before this, the publish loop derived Result and InactiveExitTimestamp from
# a FRESH `systemctl show` at publish time, seconds to minutes after the line
# was produced. Measured 2026-09-13: ops-checkout-freshness.timer failed at
# 08:50:39 (git-remote-unreadable), box-health's 09:53 tick sampled while the
# unit's 09:50:51 run was already in flight and classify_timer_staleness
# re-emitted the PRIOR line verbatim (the I8359 carry) describing the OLD
# failing run — but by the time the publish loop's `systemctl show` ran
# afterwards, that in-flight run had SUCCEEDED: ActiveState read inactive,
# Result read success, InactiveExitTimestamp read the run that just passed.
# The line and the live read now describe two different runs, and the
# published episode key was built entirely from the wrong one:
# `...-ops-checkout-freshness.timer-success-git-remote-unreadable-...` — a
# "timer job failing" page keyed on Result=success.
#
# Parsing the line's own `result=` and `failing run started ` text instead
# means the published key always describes the SAME run the line's prose
# describes, exactly as timer_failure_line_driver already guarantees for the
# driver segment. Pure string functions, testable without systemd.
timer_failure_line_result() {
    local line="$1" rest
    case "$line" in
        *"last run result="*)
            rest="${line#*last run result=}"
            rest="${rest%%,*}"
            rest="${rest%%)*}"
            printf '%s' "$rest"
            ;;
        *) printf '' ;;
    esac
}

timer_failure_line_started() {
    local line="$1" rest
    case "$line" in
        *", failing run started "*)
            rest="${line#*, failing run started }"
            rest="${rest%%, next attempt*}"
            rest="${rest%%)*}"
            printf '%s' "$rest"
            ;;
        *) printf '' ;;
    esac
}

# timer_failure_dedup_key UNIT RESULT DRIVER INACTIVE_EXIT_RAW
#
# Identity for ONE "timer job failing" finding, keyed on (unit, Result,
# DRIVER, InactiveExitTimestamp) rather than on message text plus a cooldown
# (alpha-engine-config-I7677). `systemctl show <unit> -p Result` is a LEVEL,
# not an event -- it stays e.g. `exit-code` until the unit's NEXT run, so a
# text/cooldown dedup on "timer job failing: ..." re-fires every cooldown
# window for as long as the timer's interval, up to 7 days for a weekly timer,
# on ONE already-fixed failure. Keying on the run's own identity instead means
# the SAME failing run pages once: the key only changes when
# InactiveExitTimestamp advances, which happens exactly when the timer runs
# again (success clears it; another failure is correctly a NEW page for a NEW
# run).
#
# DRIVER joined the key alpha-engine-config-I10237: two UNRELATED failures of
# one unit that both happen to report the same coarse Result (`exit-code` is
# the overwhelming majority case — see timer_failure_driver's own docstring)
# collapsed into one dedup identity even though InactiveExitTimestamp had
# advanced, because timer_failure_episode_key (below) carries the OLD key
# forward whenever its (unit, Result) prefix still matches. Folding the
# closed-vocabulary driver label into the key itself, not just the episode
# prefix, keeps this function's own contract — "the same failing run pages
# once" — exact: two runs of the SAME driver still collapse under the episode
# wrapper; a driver CHANGE cannot, because the run key it falls back to no
# longer matches the carried prefix either.
#
# Pure (date -d is a deterministic function of its argument, not of wall
# clock) so this is unit-testable without systemd -- see
# test_box_health_timer_staleness.sh.
timer_failure_dedup_key() {
    local unit="$1" result="$2" driver="$3" ts_raw="$4" ts_epoch=""
    [ -n "$ts_raw" ] && ts_epoch=$(date -d "$ts_raw" +%s 2>/dev/null)
    printf 'boxhealth-critical-timerfail-%s' \
        "$(printf '%s-%s-%s-%s' "$unit" "${result:-unknown}" "${driver:-unclassified}" "${ts_epoch:-$ts_raw}" | tr ' /:' '___')"
}

# timer_failure_send_key UNIT RESULT DRIVER — what krepis dedups a timer-failure
# page on, as distinct from its identity key (alpha-engine-config-I14071).
#
# The identity key above is per episode, and an episode ends the moment the unit
# next succeeds. A timer that fails, succeeds and fails again inside a day (the
# 5-minute emit-service-memory.timer, gha-offload-console-feeds.timer) therefore
# opens a new episode per flap, each with a new key and a new Telegram message
# for one unchanged state. Measured 2026-12-01/02 from the alert log: 22 opened
# sends on 12-02 alone, 17 of them timer findings. The send key has no run or
# episode in it, so the same (unit, Result, driver) is sent at most once per
# TIMER_FAILURE_SEND_WINDOW_MIN. Nothing is hidden: the suppressed page is still
# recorded in the alert log, the lifecycle and the clear still use the identity
# key, and a different unit, Result or DRIVER is a different send key and sends
# at once (the I10237 distinction).
TIMER_FAILURE_SEND_WINDOW_MIN=1440
timer_failure_send_key() {
    local unit="$1" result="$2" driver="$3"
    printf 'boxhealth-critical-timerfail-send-%s' \
        "$(printf '%s-%s-%s' "$unit" "${result:-unknown}" "${driver:-unclassified}" | tr ' /:' '___')"
}

# timer_failure_pinned_driver UNIT RESULT TS_RAW PRIOR_ROWS
#
# The driver already PUBLISHED for THIS SAME failing run, if PRIOR_ROWS (the
# alerted-state file's own rows, `key<TAB>severity<TAB>message`) already has
# one -- so a later poll of an UNCHANGED run reuses it instead of asking
# `timer_failure_driver` to re-classify from whatever journal evidence
# happens to still exist right now (alpha-engine-config-I10723).
#
# WHY THIS SITS UPSTREAM OF timer_failure_episode_key's OWN evidence-loss
# carry (alpha-engine-config-I10612/I10613). That fix stops a decayed
# `unattributed*` reclassification from OPENING A NEW EPISODE -- it patches
# the dedup IDENTITY, after the fact, and only in the one direction evidence
# is known to decay (a real attribution collapsing to a null one). It does
# not stop the PUBLISHED MESSAGE from showing the decayed label: the finding
# line is built from a freshly re-derived driver before the episode key ever
# sees it, so a reader of the channel history for one standing failure sees
# its cause CHANGE mid-episode even on a tick that correctly never re-paged
# (measured live: router-degraded-mode-drill.timer's 2026-09-08 10:30:29
# failure read `driver=upstream-unreachable` on 09-08/09-09 and
# `driver=unattributed-no-journal-record` on 09-13, one unchanged failure).
# And that fix protects only the real-to-null direction; any OTHER evidence
# source that can legitimately go stale between polls is still exposed to
# the same relabeling.
#
# WHY PINNING UNCONDITIONALLY (not just real-to-null) IS SAFE. A run's own
# identity is (unit, Result, InactiveExitTimestamp) -- the same three fields
# timer_failure_dedup_key already keys on -- and that identity names ONE
# execution whose journal can only ever SHRINK between polls (rotation,
# vacuum), never grow or change content. So it cannot legitimately produce a
# second, DIFFERENT real cause for the same run: once classified, it stays
# classified. A genuinely different fault always carries a different
# InactiveExitTimestamp -- the timer had to fire again to produce it -- which
# is exactly the "different run, no carry, re-derive" case below and is what
# keeps this pinning from undoing alpha-engine-config-I10237 (two DIFFERENT
# runs of llm-capability-probe.service, two different timestamps, both still
# re-derive their own driver).
#
# READ OFF THE PUBLISHED MESSAGE TEXT (field 3), not off the key: the key's
# driver segment is not reliably splittable back out (driver labels contain
# hyphens, e.g. import-or-dependency-broken), while the message text already
# carries an unambiguous `driver=X` token via timer_failure_line_driver --
# the same read-it-back-off-the-line treatment the publish loop already uses
# for the identical reason (alpha-engine-config-I10237/I10613).
#
# Matched with the same loose-prefix-plus-timestamp-suffix technique
# timer_failure_episode_key uses for its own carry, because it is answering
# the identical question here: "does PRIOR_ROWS describe the SAME run this
# poll is looking at" -- deliberately never keyed on driver, since the driver
# is exactly the value being looked up. Empty (no match) means "no prior
# classification of this run exists" -- the caller re-derives from
# `timer_failure_driver` exactly as before, which covers both a genuinely new
# run and the first poll of a brand-new episode.
#
# Pure function of its arguments (PRIOR_ROWS is passed in, not read here), so
# it is testable without systemd or a state file -- see
# test_box_health_timer_staleness.sh.
timer_failure_pinned_driver() {
    local unit="$1" result="$2" ts_raw="$3" prior_rows="$4"
    local this_run_key this_ts_suffix loose_prefix line
    this_run_key=$(timer_failure_dedup_key "$unit" "$result" "unclassified" "$ts_raw")
    this_ts_suffix="${this_run_key##*-}"
    loose_prefix="boxhealth-critical-timerfail-$(printf '%s-%s-' "$unit" "${result:-unknown}" | tr ' /:' '___')"
    line=$(printf '%s\n' "$prior_rows" | awk -F'\t' -v p="$loose_prefix" -v suf="-${this_ts_suffix}" \
        'index($1, p) == 1 && substr($1, length($1) - length(suf) + 1) == suf { print $3; exit }')
    [ -n "$line" ] || return 0
    timer_failure_line_driver "$line"
}

# timer_failure_episode_key UNIT RESULT DRIVER INACTIVE_EXIT_RAW PRIOR_KEYS
#
# The identity of a failure EPISODE — a maximal run of consecutive failures of
# one unit with one Result AND one DRIVER — rather than of a single failing
# run.
#
# WHY THIS SITS IN FRONT OF timer_failure_dedup_key (alpha-engine-config-I7677
# was right, and incomplete). Keying on the run made a WEEKLY timer page once
# per failing run instead of once per cooldown window, which is what I7677
# fixed. But the key changes exactly when the timer runs again, so for a timer
# whose cadence is SHORTER than the outage, every run is a new key: one CRITICAL
# and one RESOLVED, every cadence, for one standing condition that nobody has
# repaired.
#
# Measured 2026-08-27/28 on this box: metron-deploy-drift.timer fires hourly and
# failed for five consecutive hours. Brian received five CRITICALs and five
# RESOLVEDs — each RESOLVED an hour behind, each announcing the end of a
# condition that had not ended — for ONE undeployed commit. That is the shape
# overseer-policy.md's escalation hygiene forbids in as many words: repeated
# failures of the same component collapse into one record that accumulates
# occurrences, and "a per-run failure record on every cycle of an ongoing outage
# is not tracking, it is noise that buries the signal".
#
# WHY DRIVER JOINED RESULT IN THE PREFIX (alpha-engine-config-I10237, and
# I7677 was again right but incomplete in the same direction). `Result` is
# systemd's own coarse three-way classification (exit-code / timeout /
# oom-kill) — it is not the CAUSE. Measured live on i-09b539c844515d549:
# llm-capability-probe.service failed 2026-08-31 on `cannot import name
# 'routes' from nousergon_lib.egress` (driver=import-or-dependency-broken,
# since fixed) and again 2026-09-07 on an unrelated false-positive capability
# check (driver=unattributed-no-journal-record, alpha-engine-config-I10222).
# Both report Result=exit-code, so a Result-only prefix carried the 8/31 key
# forward across the 9/7 failure and the second, DIFFERENT fault never paged
# — `alerts.publish: dedup_skipped=True` on every tick for a week. Folding
# DRIVER into the prefix makes a driver change open a new episode exactly the
# way a Result change already does, while two consecutive runs that share the
# same driver still collapse into the one page the class of fix above exists
# to guarantee.
#
# The properties that made I7677 correct all survive:
#
#   * a repaired unit clears. Success drops the finding, the key vanishes from
#     the prior rows, publish_clears fires exactly once, and the NEXT failure
#     finds nothing to carry and opens a new episode with its own timestamp.
#   * a different Result is a different episode — `exit-code` becoming `timeout`
#     is a different fault and pages again, because the prefix includes Result.
#   * a different DRIVER is a different episode, even under the SAME Result —
#     see above.
#   * two units never share an episode: the prefix includes the unit.
#   * it is not a cooldown. Nothing here is time-based, so it cannot expire into
#     a re-page of an already-fixed run, which is the failure I7677 removed.
#
# PRIOR_KEYS is passed in rather than read here so this stays a pure function of
# its arguments, testable in test_box_health_timer_staleness.sh without systemd
# and without a state file.
#
# EVIDENCE LOSS IS NOT A NEW CAUSE (alpha-engine-config-I10612/I10613). The
# journal is not durable — box_hygiene.sh's weekly vacuum (I10612) or plain
# rotation can remove the failing run's own journal entries between two ticks
# that read the SAME still-failing run. When that happens
# `timer_failure_driver` degrades from whatever it had named to
# `unattributed-no-journal-record` even though nothing about the failure
# changed. Measured 2026-09-13: router-degraded-mode-drill.timer, failing
# since 2026-09-08 10:30:29 under driver=upstream-unreachable, had its journal
# vacuumed at 09:20; box_health.sh's very next tick (09:22:07) re-read the same
# InactiveExitTimestamp, got driver=unattributed-no-journal-record, and — under
# the I10237 exact (unit, Result, driver) prefix — opened a brand-new episode
# for a condition that had not changed. Brian received a CRITICAL and a
# RESOLVED for nothing.
#
# THE FIX, and why it does not undo I10237. An `unattributed*` driver is
# treated as missing evidence, not a differing cause, ONLY when it is reporting
# the SAME failing run a prior key already covers — checked by comparing the
# run's own timestamp segment (what timer_failure_dedup_key encodes as the
# trailing epoch), not merely unit+Result. I10237's own regression case
# (llm-capability-probe.service: import-or-dependency-broken on 2026-08-31,
# unattributed-no-journal-record on 2026-09-07) has two DIFFERENT
# InactiveExitTimestamps — a new run, evidence simply never existed for it —
# so the timestamp check fails there and it still opens its own episode,
# exactly as I10237 requires. Only a driver change between two REAL
# (non-`unattributed*`) values ever means a genuinely different fault; that
# path is unchanged.
timer_failure_episode_key() {
    local unit="$1" result="$2" driver="$3" ts_raw="$4" prior_keys="$5" prefix carried
    # The run key's leading segments, up to but not including the timestamp.
    # `tr` is per-character, so translating the joined string and translating
    # the pieces separately give the same bytes — this really is a prefix of
    # what timer_failure_dedup_key produces.
    prefix="boxhealth-critical-timerfail-$(printf '%s-%s-%s-' "$unit" "${result:-unknown}" "${driver:-unclassified}" | tr ' /:' '___')"
    carried=$(printf '%s\n' "$prior_keys" | awk -v p="$prefix" 'index($0, p) == 1 { print; exit }')

    if [ -z "$carried" ]; then
        case "$driver" in
            unattributed|unattributed-no-journal-record)
                # Loosen the prefix to (unit, Result) — any driver — but require
                # the SAME run identity (the dedup key's own trailing timestamp
                # segment) before carrying: only that combination is evidence
                # loss for a run already open, never a genuinely new failure.
                local this_run_key this_ts_suffix loose_prefix
                this_run_key=$(timer_failure_dedup_key "$unit" "$result" "$driver" "$ts_raw")
                this_ts_suffix="${this_run_key##*-}"
                loose_prefix="boxhealth-critical-timerfail-$(printf '%s-%s-' "$unit" "${result:-unknown}" | tr ' /:' '___')"
                carried=$(printf '%s\n' "$prior_keys" | awk -v p="$loose_prefix" -v suf="-${this_ts_suffix}" \
                    'index($0, p) == 1 && substr($0, length($0) - length(suf) + 1) == suf { print; exit }')
                ;;
        esac
    fi

    if [ -n "$carried" ]; then
        printf '%s' "$carried"
    else
        timer_failure_dedup_key "$unit" "$result" "$driver" "$ts_raw"
    fi
}

# problem_identity LINE — the stable IDENTITY of one problem line, which is what
# confirm-on-retry intersects on.
#
# For every line but two this IS the line: an exact-match intersection is the
# correct and strictest thing, and widening it where it is not needed would let
# two genuinely different problems confirm each other.
#
# The two exceptions are the unit-level failure findings, whose DETAIL TEXT can
# legitimately change between two samples of ONE tick. Measured 2026-09-06 on
# i-09b539c844515d549, the tick starting 12:07:21 UTC:
#
#   sample 1 (12:07:34) — the triggered service was ActiveState=activating, so
#     `Result` read `success` and classify_timer_staleness re-emitted the PRIOR
#     line verbatim (the I8359 carry): `... failing run started 11:07:00 ...`
#   samples 2-4 (12:07:48 / 12:08:05 / 12:08:20) — the run had finished and
#     failed: `... failing run started 12:07:21 ...`
#
# Both lines assert the same true thing, and neither is present in the other's
# sample, so the byte-identical intersection emptied the confirmed set.
# publish_clears then fired `alerts.clear` at 12:08:33 for a condition that had
# not ended, the key left ALERTED_STATE, and the next tick at 12:18 — all four
# samples agreeing again — found no prior key to carry and opened a NEW episode.
# Brian received that CRITICAL/RESOLVED pair twice on 2026-09-06, at 05:07 and
# 12:07 UTC, for ONE standing condition.
#
# WHY THIS IS A CLASS AND NOT ONE TIMER. box-health.timer is OnUnitActiveSec=10min
# so its ticks drift against the wall clock, and the confirmation window is only
# ~12s wide. Any hourly timer whose service runs a few seconds will land its run
# inside that window a couple of times a day. The I8359 carry covers only the
# case where all four samples fall INSIDE the run; this covers the case where the
# run ENDS in the middle of the window.
#
# The identity is the unit — the text up to the ` (` that opens the detail —
# because that is exactly what the episode key is built from
# (timer_failure_episode_key's prefix is unit + Result + driver, since
# alpha-engine-config-I10237). Everything after it is evidence about the
# current run, which is precisely what may legitimately move.
#
# Pure function of its argument, testable without systemd.
problem_identity() {
    case "$1" in
        "timer job failing: "*|"unit failed and otherwise unmonitored: "*)
            printf '%s' "${1%% (*}" ;;
        *)  printf '%s' "$1" ;;
    esac
}

# confirm_intersect RUNNING NEXT — the confirm-on-retry intersection, taken on
# IDENTITY rather than on bytes, keeping the FRESHER line.
#
# Two properties, both load-bearing:
#
#   * a problem survives iff its identity is present in BOTH sets. For every
#     line except the two unit-failure findings the identity is the line, so
#     this is the same strict set intersection `comm -12` performed.
#   * the surviving line is NEXT's — the newest sample — so a timer finding
#     confirmed across the window is published naming the newest failing run,
#     not the stale text sample 1 happened to carry.
#
# Output is sorted, like the `comm -12` it replaces. publish_problems derives
# the set-derived tiers' dedup key from the joined problem set, so an unstable
# ordering would mint a new key — and a new page — for an unchanged set.
#
# Pure function of its two arguments: no systemd, no clock, no state file.
confirm_intersect() {
    local running="$1" next="$2" line ident
    local -A fresh=()
    while IFS= read -r line; do
        [ -n "$line" ] || continue
        fresh["$(problem_identity "$line")"]="$line"
    done <<< "$next"
    while IFS= read -r line; do
        [ -n "$line" ] || continue
        ident="$(problem_identity "$line")"
        [ -n "${fresh[$ident]+set}" ] || continue
        printf '%s\n' "${fresh[$ident]}"
    done <<< "$running" | sort
}

# classify_throttle_delta — decide whether a cgroup's MemoryHigh throttling is
# ACTIVE, from the counter's movement rather than its total.
#
# memory.events::high is MONOTONIC for the life of the cgroup: it only resets
# when the cgroup is recreated (a service restart or a reboot). Alerting on
# `> 0` therefore has two defects that make it useless as a signal:
#
#   1. One transient spike at 03:00 pages forever. The condition can never
#      clear on its own.
#   2. FIXING THE CAP DOES NOT CLEAR IT. The alert survives the remedy, so it
#      cannot be used to confirm that the remedy worked — which is precisely
#      what config-I5216's acceptance criteria ask it to do.
#
# It also cannot distinguish "throttled 7000 times in the last hour" from
# "throttled once three weeks ago". Only the delta between samples can.
#
# Pure function of its arguments so the threshold behaviour is unit-testable.
#
#   $1 unit name  $2 current counter  $3 baseline counter (EMPTY on first run)
#   $4 minimum delta to report
#   $5 reclaim stall — memory.pressure `some avg60` percent, EMPTY if unreadable
# throttle_baseline UNIT — the counter recorded at the end of the previous RUN,
# or empty if there is none. Empty is a valid, expected state (first run after
# a deploy or reboot) and classify_throttle_delta treats it as "no comparison".
throttle_baseline() {
    [ -r "$THROTTLE_STATE" ] || return 0
    awk -v u="$1" '$1==u {print $2; found=1} END{if(!found) print ""}' \
        "$THROTTLE_STATE" 2>/dev/null
}

# throttle_baseline_write — snapshot every monitored unit's counter. Called
# ONCE per run, after alerting, never between confirmation samples (see the
# call site for why that ordering is load-bearing).
throttle_baseline_write() {
    local s evt c tmp
    mkdir -p "$THROTTLE_STATE_DIR" 2>/dev/null || return 0
    tmp="${THROTTLE_STATE}.$$"
    : > "$tmp" || return 0
    for s in "${SERVICES[@]}"; do
        evt="/sys/fs/cgroup/system.slice/${s}/memory.events"
        [ -r "$evt" ] || continue
        c=$(awk '/^high/{print $2}' "$evt" 2>/dev/null)
        case "$c" in ''|*[!0-9]*) continue ;; esac
        printf '%s %s\n' "$s" "$c" >> "$tmp"
    done
    # Atomic swap: a half-written state file would produce garbage baselines on
    # the next run, and a garbage baseline reads as a huge delta.
    mv -f "$tmp" "$THROTTLE_STATE" 2>/dev/null || rm -f "$tmp"
}

classify_throttle_delta() {
    local name="$1" current="$2" baseline="$3" floor="$4" stall="${5-}" delta

    case "$current" in ''|*[!0-9]*)
        echo "watchdog: cannot read cgroup throttle counter for $name"
        return ;;
    esac

    # No baseline yet — first run after a deploy or reboot. Nothing to compare
    # against, and reporting the lifetime total here would reintroduce exactly
    # the defect this replaces. Silent by design; the next sample has a
    # baseline. Sustained throttling is still caught 10 minutes later.
    case "$baseline" in ''|*[!0-9]*) return ;; esac

    delta=$((current - baseline))
    # A counter that went BACKWARDS means the cgroup was recreated (service
    # restarted) between samples. Not an error and not throttling — the next
    # sample re-baselines.
    [ "$delta" -lt 0 ] && return

    [ "$delta" -ge "$floor" ] || return

    # ── the harm gate (CGROUP_STALL_MIN) ─────────────────────────────────────
    # An unreadable stall reading REPORTS. Absence of evidence is not evidence
    # of absence, and this whole file's recurring defect has been a check whose
    # silent path was also its broken path (I4512's unparseable PSI predicate,
    # the unwritable state dir, the User=ec2-user mkdir). A gate that fails
    # closed would join that list.
    if [ -n "$stall" ] && awk -v v="$stall" -v m="$CGROUP_STALL_MIN" \
            'BEGIN{exit !(v+0 < m+0)}' 2>/dev/null; then
        # The snapshot captures stderr for the run record.
        printf 'box_health: %s throttle detail: %sx MemoryHigh since last check, some avg60=%s%% — below CGROUP_STALL_MIN=%s, not reported\n' \
            "$name" "$delta" "$stall" "$CGROUP_STALL_MIN" >&2
        return
    fi

    # STATIC problem text. The delta is deliberately NOT in this line: the alert
    # dedup key is derived from the problem SET (publish_problems --dedup-key),
    # so a count that changes every tick produces a new key every tick and the
    # 60-minute dedup window never suppresses anything. One standing condition
    # re-published as a new alert on every sample is what "33x", "51x", "56x"
    # were — three notifications about one undersized cap. Same rule, same
    # reason, as the `memory pressure:` line above, which moves its live
    # percentage to the journal for the sibling reason (confirmation
    # intersection). The numbers live in the journal line below.
    printf 'box_health: %s throttle detail: %sx MemoryHigh since last check, some avg60=%s%%\n' \
        "$name" "$delta" "${stall:-unreadable}" >&2
    if [ -z "$stall" ]; then
        # Distinct text, because the two states are distinct findings and a
        # single string would make the journal the only place to tell them
        # apart. This one is a watchdog-coverage statement: the gate could not
        # be evaluated, so the burst is reported unjudged.
        echo "cgroup throttle: $name is throttling against its MemoryHigh cap; stall reading unavailable"
    else
        echo "cgroup throttle: $name is throttling against its MemoryHigh cap with measurable reclaim stall"
    fi
}

# emit_hygiene_envelope LINES — the info tier's delivery path.
#
# Called on EVERY exit path, including the all-healthy early exits, with an
# empty argument when there is nothing to report. principles.md §7: a component
# emitting nothing is not healthy, it is unobserved, and a surface that
# publishes only when something is wrong cannot be distinguished from one that
# has died.
#
# A FAILURE HERE IS RETURNED, NOT SWALLOWED (alpha-engine-config-I9044). It used
# to end in `|| true` and both guards returned 0, on the reasoning that a
# rendering failure must not manufacture a box-health problem. That reasoning
# still holds — this never pages and never enters the problem set — but the
# console is now the sole delivery path for the `warning` tier and for every
# clear whose opener did not buzz, so "the emitter could not publish" is the
# difference between routed and vanished. The caller uses this rc for exactly
# one thing: to fall back to the channel. Nothing else reads it.
emit_hygiene_envelope() {
    [ -x "$VENV_PY" ] || { echo "box_health: hygiene envelope skipped, no venv python ($VENV_PY)" >&2; return 1; }
    [ -r "$HYGIENE_EMITTER" ] || { echo "box_health: hygiene emitter missing ($HYGIENE_EMITTER)" >&2; return 1; }
    printf '%s\n' "${1:-}" | "$VENV_PY" "$HYGIENE_EMITTER" >/dev/null
}

# publish_verdict COUNT — put the watchdog's OWN conclusion on the metrics path.
#
# Why this exists (config-I5211): until now the verdict travelled ONLY via
# `krepis.alerts publish` (SNS + Telegram). Metrics and alerts are separate code
# paths with separate failure modes, so a broken alert path means a confirmed
# problem is found and then silently dropped — while emit_metrics keeps
# publishing happily, so the box-liveness alarm stays green. The box looks
# healthy precisely because the part that says otherwise is the part that broke.
# That is not hypothetical on this fleet: `python -m nousergon_lib.alerts` was a
# guard-less silent exit-0 no-op on lib 0.81.0 (config#1646).
#
# A count, deliberately, not the problem text. WHICH problem and WHY is the
# on-box alert's job and it does it well; duplicating that detail into CloudWatch
# would make both layers wrong in the same way when the source is wrong. This
# layer answers one question the other cannot: "is the watchdog finding
# anything, regardless of whether it can tell me about it?"
#
# Journal-only since 2026-10-09 (journal_gauge, alpha-engine-config-I11792):
# the independent channel it was built to be is health_problems_unalerted
# below, which IS on CloudWatch and IS alarmed.
publish_verdict() {
    journal_gauge health_problems "${1:-0}"
}

# UNALERTED_CRITICALS — how many critical problem LINES this run found and then
# could not deliver through krepis.alerts. Incremented by publish_problems.
UNALERTED_CRITICALS=0

# publish_unalerted COUNT — the metric the CloudWatch backstop actually alarms
# on (alpha-engine-config-I8035).
#
# WHY THIS EXISTS, AND WHY health_problems COULD NOT BE IT. publish_verdict
# above is a LEVEL: it republishes the current critical count every tick. Two
# of its inputs are themselves levels — `timer job failing:` is derived from
# `systemctl show -p Result`, which stays `exit-code` until the unit's NEXT
# run. So ONE failing daily timer holds the level for ~144 consecutive ticks.
#
# Measured on i-09b539c844515d549 over 274 runs, 2026-08-07..21:
#   `timer job failing: ops-config-drift.timer`  175 ticks  <-  3 actual failures
# and `alpha-engine-dashboard-health-problems` transitioned ALARM<->OK 15 times
# in 13 days. Both AlarmActions and OKActions point at the alpha-engine-alerts
# SNS topic, so that is 30 emails for 3 failures — on top of the krepis.alerts
# page that had already been delivered for each one.
#
# THE ALERT PATH ALREADY SOLVED THIS. timer_failure_dedup_key (config-I7677)
# keys each timer finding on (unit, Result, InactiveExitTimestamp) precisely so
# that one failing RUN pages once rather than once per cooldown window. That fix
# was never inherited here, because this path deliberately does not look at the
# alert path at all.
#
# The resolution keeps both properties instead of trading one for the other.
# `health_problems` stays exactly what it was — an independent level, published
# every run, carrying no alarm action, readable on the console and in history.
# `health_problems_unalerted` counts only criticals whose `krepis.alerts publish`
# FAILED, and the alarm moves onto it. That is the condition the alarm's own
# description has always named:
#
#   "box_health.sh confirmed >=1 problem it may not have been able to alert
#    about (config-I5211)"
#
# I5211's argument survives intact: this is still a second, independent code
# path, and the case it was built for — a silently no-op alerts module, the
# config#1646 class — makes every publish fail, so this metric goes non-zero and
# the alarm fires. What stops is the duplication of pages that DID land.
#
# Published on EVERY exit path including the all-healthy ones (principles.md
# §7): a series that stops must stay distinguishable from a healthy zero, which
# is the same contract publish_verdict already keeps.
#
# KNOWN LIMIT, stated rather than implied: if box_health.sh dies before reaching
# a publish, neither metric updates and the alarm sees missing data, which is
# `notBreaching` by design. That silence is covered by box-health.timer's
# dead-man row in budget.yaml, not here — two alarms breaching on one silence is
# the double-page this file already refuses elsewhere.
publish_unalerted() {
    aws cloudwatch put-metric-data --namespace "AlphaEngine/Box" \
        --metric-data \
        "MetricName=health_problems_unalerted,Dimensions=[{Name=InstanceId,Value=${INSTANCE_ID}}],Value=${1:-0},Unit=Count" \
        2>&1 | head -1 | sed 's/^/box_health: unalerted publish failed: /' >&2 || true
}

# ── Condition lifecycle: emit the terminator (alpha-engine-config-I8105) ────
#
# THE DEFECT THIS CLOSES. Every alert this script emitted was write-once: a
# CRITICAL on detection and NOTHING when the condition ended. Measured
# 2026-08-21 on i-09b539c844515d549 — litellm-config-reconcile.timer failed
# 18:40:28 and 18:50:28 UTC and recovered 18:53:12 (14 green runs since);
# ops-config-drift.timer failed 20:02:30 and 20:09:49 and recovered 20:23:47.
# Three CRITICAL pages, zero all-clears. Every page was CORRECT when sent —
# each failure survived its own next scheduled attempt, so confirm-on-retry
# behaved exactly as designed, and nothing about detection is changed here.
# What was missing is the other end of the record, and without it a human
# triaging a digest has to re-measure every condition by hand, the alert-drain
# can never learn a condition ended, and the console's last known state is
# permanently the failure.
#
# NOT A SECOND PROSE EMAIL. The clear rides krepis.alerts' open/clear
# primitive: state=cleared plus the ORIGINATING PAGE'S identity key on the
# nousergon.alert.v1 event, so alert_drain_ingest.py pairs page to clear on a
# field rather than by string-matching prose. It is published at `info` and
# silently (delivered, no phone push): a clear that buzzes at 8pm is a second
# alert, not a resolution.

# Rows for the conditions published THIS run, accumulated by publish_problems.
# Initialised (not merely declared) — `set -u` turns an unset accumulator into
# a dead watchdog, the same way it did for undeclared_state above.
ALERTED_NOW=""
# Count of clears that were DUE and could not be published. Its own series:
# a missing terminator is invisible by construction, so the only way it is not
# a silent regression is a number whose non-zero is the finding.
UNPUBLISHED_CLEARS=0

# ── Console-routed pages and clears (alpha-engine-config-I9044) ────────────
#
# A CLEAR INHERITS THE DESTINATION OF THE PAGE IT TERMINATES. A terminator for
# a page Brian was woken for is OWED to him and goes to the channel exactly as
# before. A terminator for a page that never buzzed — `warning`, `info` — is
# not a second announcement of a non-event: it is recorded on the console,
# through the same fleet_check_result envelope emit_box_health_hygiene.py
# already publishes on EVERY run.
#
# THE ROUTE IS DECIDED, NOT DEFERRED. Items land in these accumulators and
# finalize_alert_lifecycle emits the envelope; if that emit FAILS or the
# console is unavailable, console_route_fallback publishes every one of them
# to the channel as it would have gone before. The fallback is the invariant
# (alpha-engine-config-I7857): the change may make a terminator quieter, never
# absent.
#
# Parallel arrays rather than a delimited string: a clear message is
# multi-line by construction, and this script is asserted to run under bash
# 3.2 where an associative array is not available.
CONSOLE_ROUTED_LINES=""
CONSOLE_CLEAR_KEYS=()
CONSOLE_CLEAR_MSGS=()
DEFERRED_PAGE_SEV=()
DEFERRED_PAGE_WIN=()
DEFERRED_PAGE_DKEY=()
DEFERRED_PAGE_MSG=()
DEFERRED_PAGE_COUNT=()
# Pages routed OFF the operator chat but still published to the alert bus
# (alpha-engine-config-I14071, Brian 2026-12-03: a finding whose "You:" line is
# "nothing" does not belong in his Telegram). Published by
# finalize_alert_lifecycle with `--destination console_only` once the console
# envelope that carries them is written; sent to the channel exactly as before
# if it is not (the I7857 invariant, same as DEFERRED_PAGE_* above).
CONSOLE_PAGE_SEV=()
CONSOLE_PAGE_WIN=()
CONSOLE_PAGE_DKEY=()
CONSOLE_PAGE_MSG=()
CONSOLE_PAGE_COUNT=()
CONSOLE_PAGE_SENDKEY=()

# krepis_supports_clear — does the INSTALLED krepis carry the open/clear pair?
#
# A CAPABILITY PROBE, NOT A VERSION COMPARISON. This box installs krepis from a
# pinned requirement (requirements.txt), which lags the library by design, and
# the alerts CLI's `clear` subcommand on a krepis without it exits 2 from
# argparse (this sentence deliberately does not spell the invocation out: the
# fleet alert-source scanner matches the `-m <module>` adjacency in PROSE as
# well as in code, and a comment is not an emitter)
# — indistinguishable at the call site from a real delivery failure, and it
# would drive UNPUBLISHED_CLEARS non-zero for a version skew rather than for a
# fault. Asking the module what it has is exact, costs one interpreter start on
# the non-clean path only, and self-heals the moment the pin moves: no clear is
# lost, because a condition still standing is still in the state file.
krepis_supports_clear() {
    "$ALERT_PY" -c 'import krepis.alerts as a; raise SystemExit(0 if hasattr(a, "publish_clear") else 1)' \
        </dev/null >/dev/null 2>&1
}

# Cached wrapper. Resolved LAZILY and at most once per run: a run whose clears
# are all console-routed never needs the answer, and must not pay an
# interpreter start to be told something it will not use.
#   1 = supported, 0 = not, empty = not yet asked.
KREPIS_CLEAR=""
krepis_clear_supported() {
    if [ -z "$KREPIS_CLEAR" ]; then
        if krepis_supports_clear; then KREPIS_CLEAR=1; else KREPIS_CLEAR=0; fi
    fi
    [ "$KREPIS_CLEAR" = "1" ]
}

# krepis_push_set_load — the severities that actually BUZZ Brian's phone, read
# from the installed krepis rather than restated here.
#
# WHY ASKED RATHER THAN HARDCODED. This set is the whole routing predicate for
# clears, and it lives in krepis/alerts.py as SEVERITY_PHONE_PUSH. A copy of it
# in this file would be a second implementation of someone else's constant: the
# day krepis narrows the set to `critical` alone, a hardcoded copy would keep
# sending `error` terminators into the channel for pages that had stopped
# buzzing — the exact miscalibration this change removes, re-created by drift.
# The probe is the same shape as krepis_supports_clear above and costs one
# interpreter start, on the non-clean path only.
#
# NOT A SILENT SWALLOW. (a) The failure mode is "the installed krepis does not
# expose its push set"; (b) the primary deliverable survives — the default is
# the set krepis has shipped since the lifecycle pair landed, which routes MORE
# clears to the channel, never fewer; (c) it is recorded on stderr and captured
# by journald.
KREPIS_PUSH_SET=""
krepis_push_set_load() {
    [ -n "$KREPIS_PUSH_SET" ] && return 0
    KREPIS_PUSH_SET=$("$ALERT_PY" -c 'import krepis.alerts as a; s = getattr(a, "SEVERITY_PHONE_PUSH", None) or getattr(a, "SEVERITY_PUSH", None) or []; print(" ".join(sorted(s)))' \
        </dev/null 2>/dev/null)
    if [ -z "$KREPIS_PUSH_SET" ]; then
        KREPIS_PUSH_SET="error critical"
        echo "box_health: could not read krepis' phone-push severity set — assuming '$KREPIS_PUSH_SET', which routes MORE clears to the channel, never fewer" >&2
    fi
    return 0
}

# clear_destination SEVERITY — `channel` if a page at this severity buzzed the
# operator's phone, `console` otherwise.
#
# A PURE FUNCTION of its argument and $KREPIS_PUSH_SET, so it is testable in a
# bash with no krepis, no systemd and no network — which is how the routing
# decision is proven rather than read.
#
# An EMPTY severity fails toward the CHANNEL, deliberately, and in the same
# direction as classify_problem_severity's default arm: a state row whose
# severity field could not be read is a page we cannot prove was quiet, and an
# owed terminator is never withheld on a guess.
clear_destination() {
    local severity="$1"
    if [ -z "$severity" ]; then echo channel; return 0; fi
    case " $KREPIS_PUSH_SET " in
        *" $severity "*) echo channel ;;
        *)               echo console ;;
    esac
}

# krepis_supports_publish_lifecycle — the SAME probe, for the OTHER half of the
# lifecycle pair (alpha-engine-config-I8105 follow-up).
#
# WHY THIS WAS MISSING AND WHAT IT COST. `krepis_supports_clear` above reasons
# correctly that a version skew must not be reported as a delivery failure —
# and then guards only the `clear` call. The lifecycle arguments added to the
# PUBLISH call in the same change got no such probe, so the two halves of one
# feature degraded in opposite directions: a skewed clear said so and carried
# on, a skewed publish exited 2 from argparse and was counted as a page nobody
# received.
#
# Measured on i-09b539c844515d549 from 2026-08-22 01:41 to 2026-08-25, every
# 10-minute tick:
#
#   <the alerts CLI>: error: unrecognized arguments: [the two lifecycle
#   flags]  ->  box_health: critical publish failed   (x2 criticals, 1 warning)
#
# (That transcript deliberately does not spell the module invocation out, for
# the reason krepis_supports_clear states above: the fleet alert-source scanner
# matches the `-m <module>` adjacency in PROSE as well as in code, and reads a
# comment as a sourceless emitter.)
#
# health_problems_unalerted sat at 2-3 for three days and the CloudWatch
# backstop stayed in ALARM. The backstop was RIGHT — the alert path really was
# broken — but the break was a pin lagging a call site, and both real findings
# behind it (llm-capability-probe.timer, ops-config-drift.timer) reached nobody
# for three days. A degrade here would have delivered them, without the
# lifecycle metadata, and said so.
#
# Probes the FUNCTION SIGNATURE rather than the CLI: argparse's flags are
# derived from it, one interpreter start answers both, and a parser error is
# exactly what this exists to avoid provoking.
#
# NOT A SILENT SWALLOW. (a) The failure mode is "the installed krepis predates
# the lifecycle pair"; (b) the page itself — the primary deliverable — is
# published without the lifecycle arguments, which is precisely how every page
# was published before I8105; (c) it is recorded on stderr, captured by
# journald, and the pin-lag condition is independently a FINDING from
# check-krepis-venv-drift.sh once crucible-dashboard declares its floor.
krepis_supports_publish_lifecycle() {
    "$ALERT_PY" -c 'import inspect, krepis.alerts as a; raise SystemExit(0 if {"state", "identity_key"} <= set(inspect.signature(a.publish).parameters) else 1)' \
        </dev/null >/dev/null 2>&1
}

# Resolved at most once per run, on the non-clean path only: the probe costs an
# interpreter start and publish_problems can be called several times.
#   1 = supported, 0 = not, empty = not yet asked.
KREPIS_PUBLISH_LIFECYCLE=""
krepis_publish_lifecycle_args() {
    if [ -z "$KREPIS_PUBLISH_LIFECYCLE" ]; then
        if krepis_supports_publish_lifecycle; then
            KREPIS_PUBLISH_LIFECYCLE=1
        else
            KREPIS_PUBLISH_LIFECYCLE=0
            echo "box_health: installed krepis predates the publish lifecycle pair — paging WITHOUT it (bump the krepis pin; see infrastructure/krepis-floor.txt)" >&2
        fi
    fi
    [ "$KREPIS_PUBLISH_LIFECYCLE" = "1" ]
}

# box_health_alert_class DKEY — the condition a critical page names, so this
# component's registry row decides whether it reaches a person (krepis send
# gate): a failed timer is stored, a service down, memory pressure or a full
# disk pages. Probed like the lifecycle pair: an older krepis pages as before.
box_health_alert_class() {
    case "${1#boxhealth-*-}" in
        timerfail-*) echo box_health.timer_failed ;;
        service_*) echo box_health.service_down ;;
        memory_*) echo box_health.memory_pressure ;;
        disk_critical*) echo box_health.disk_critical ;;
        *) echo box_health.other ;;
    esac
}
KREPIS_ALERT_CLASS=""
krepis_alert_class_arg() {
    if [ -z "${KREPIS_ALERT_CLASS:-}" ]; then
        KREPIS_ALERT_CLASS=0
        "$ALERT_PY" -c 'import inspect, krepis.alerts as a; raise SystemExit(0 if "alert_class" in inspect.signature(a.publish).parameters else 1)' \
            </dev/null >/dev/null 2>&1 && KREPIS_ALERT_CLASS=1
    fi
    [ "$KREPIS_ALERT_CLASS" = "1" ]
}

# alerted_state_prior — rows written by the previous run, or empty.
# Empty is a valid, expected state (first run after a deploy, reboot, or a
# recreated state dir) and means exactly "nothing was alerted": everything
# found this run is `opened`, and no clear is due. It never means "clear
# everything".
alerted_state_prior() {
    [ -r "$ALERTED_STATE" ] || return 0
    cat "$ALERTED_STATE" 2>/dev/null
}

# alerted_timer_finding UNIT — the "timer job failing:" line this unit carried
# on the PREVIOUS run, or empty.
#
# Reads the same state file the lifecycle diff uses, matching on the timerfail
# key's unit segment rather than on message text: the message embeds a
# timestamp and a next-attempt time, so a text match would be a moving target
# while the key's unit segment is stable. Used only on the mid-run path in
# classify_timer_staleness (alpha-engine-config-I8359).
#
# Stable within a run -- the file is not rewritten until alerted_state_write on
# the way out -- so all four confirm-on-retry samples see the same answer,
# which is what keeps the carried line confirmable.
alerted_timer_finding() {
    local unit="$1"
    alerted_state_prior | awk -F'\t' -v k="boxhealth-critical-timerfail-${unit}-" \
        'index($1, k) == 1 { print $3; exit }'
}

# alerted_timer_key UNIT — the identity KEY this unit's finding was published
# under on the PREVIOUS run, or empty.
#
# Same row, same prefix match and the same stability argument as
# alerted_timer_finding above; field 1 instead of field 3. Used only by the
# publish loop's in-flight branch, which needs the key and not the text: the
# text it is publishing came from the confirmed set, and re-deriving the key
# from an in-flight unit is what mints a spurious `-success-` episode.
alerted_timer_key() {
    local unit="$1"
    alerted_state_prior | awk -F'\t' -v k="boxhealth-critical-timerfail-${unit}-" \
        'index($1, k) == 1 { print $1; exit }'
}

# alerted_state_lifecycle KEY — `still_open` if the previous run alerted on
# this exact identity key, `opened` otherwise. Pure function of the state file
# plus its argument, so it is testable without systemd or S3.
alerted_state_lifecycle() {
    local key="$1"
    if alerted_state_prior | cut -f1 | grep -qxF "$key"; then
        echo still_open
    else
        echo opened
    fi
}

# alerted_state_write ROWS — atomic swap, same reason throttle_baseline_write
# uses one: a half-written prior produces a garbage diff on the next run, and a
# garbage diff here means either a clear for a live condition or no clear at
# all for one that ended.
alerted_state_write() {
    local tmp
    mkdir -p "$THROTTLE_STATE_DIR" 2>/dev/null || return 0
    tmp="${ALERTED_STATE}.$$"
    printf '%s' "$1" > "$tmp" 2>/dev/null || { rm -f "$tmp"; return 0; }
    mv -f "$tmp" "$ALERTED_STATE" 2>/dev/null || rm -f "$tmp"
}

# publish_clears — emit one terminator per identity key that was alerted on
# last run and is NOT alerted on this run.
#
# THE DIFF IS TAKEN ON THE KEY, NOT ON THE MESSAGE TEXT. The key already IS the
# condition's identity: for the set-derived tiers publish_problems derives it
# from the problem set, so a set that changed at all is a different page; for
# timer findings it is (unit, Result, InactiveExitTimestamp) per
# alpha-engine-config-I7677, deliberately not a computed relative age. A key
# present then and absent now is therefore exactly "that page's condition is
# over", which is the only claim a clear is allowed to make.
publish_clears() {
    local prior_rows="$1" current_rows="$2"
    [ -n "$prior_rows" ] || return 0

    local gone_keys
    gone_keys=$(comm -23 \
        <(printf '%s\n' "$prior_rows" | cut -f1 | grep -v '^$' | sort -u) \
        <(printf '%s\n' "$current_rows" | cut -f1 | grep -v '^$' | sort -u))
    [ -n "$gone_keys" ] || return 0

    krepis_push_set_load

    local key lines msg _cl sev dest joined
    while IFS= read -r key; do
        [ -n "$key" ] || continue
        # Every line that page carried, so the clear names what ended rather
        # than only that something did.
        lines=$(printf '%s\n' "$prior_rows" | awk -F'\t' -v k="$key" '$1==k {print $3}')
        # FIELD 2 IS THE SEVERITY THE OPENING PAGE CARRIED, and reading it is
        # the whole of alpha-engine-config-I9044. publish_problems has recorded
        # it on every row since the lifecycle pair landed and alerted_state_write
        # persists it, so the opener's loudness already survives to this run —
        # it was simply thrown away here.
        sev=$(printf '%s\n' "$prior_rows" | awk -F'\t' -v k="$key" '$1==k {print $2; exit}')
        msg="dashboard EC2 (${INSTANCE_ID}) health alert resolved:"
        while IFS= read -r _cl; do
            [ -n "$_cl" ] || continue
            msg="$msg"$'\n'" - $_cl"
        done <<< "$lines"

        dest=$(clear_destination "$sev")
        if [ "$dest" = "console" ]; then
            # Queued, not dropped: finalize_alert_lifecycle renders these onto
            # the console envelope, and falls back to this same channel publish
            # if that render fails. NOT counted as unpublished — a clear on the
            # console is DELIVERED, and inflating health_clears_unpublished with
            # successful deliveries would retire the one number whose non-zero
            # is the finding.
            CONSOLE_CLEAR_KEYS[${#CONSOLE_CLEAR_KEYS[@]}]="$key"
            CONSOLE_CLEAR_MSGS[${#CONSOLE_CLEAR_MSGS[@]}]="$msg"
            joined=$(printf '%s' "$lines" | tr '\n' ';' | sed 's/;$//; s/;/; /g')
            CONSOLE_ROUTED_LINES="${CONSOLE_ROUTED_LINES}clear: ${key} — ${sev} page resolved: ${joined}"$'\n'
            continue
        fi
        # </dev/null inside publish_channel_clear: this loop is fed by a
        # here-string, and a child that reads stdin would eat the remaining
        # keys — every clear after the first would silently never be attempted.
        publish_channel_clear "$key" "$msg" \
            || UNPUBLISHED_CLEARS=$((UNPUBLISHED_CLEARS + 1))
    done <<< "$gone_keys"
}

# publish_channel_clear KEY MSG — the terminator as it has always been sent.
# Returns non-zero when it reached nobody, which is the only condition
# health_clears_unpublished is allowed to count.
publish_channel_clear() {
    local key="$1" msg="$2"
    # LOG ONLY (alpha-engine-config-I14071, Brian's 2026-11-06 ruling): a
    # critical is sent once and NO recovery message ever reaches Telegram. The
    # terminator is still recorded in the alert log (krepis `clear` with
    # --no-telegram --no-sns) and on the journal, keyed on the page's
    # identity_key; it is simply never fanned out. A record that fails to write
    # is a journal line, not a missed delivery, so this never returns non-zero
    # and never inflates health_clears_unpublished.
    echo "box_health: recovery (log only, not sent) key=$key: ${msg//$'\n'/ }" >&2
    if krepis_clear_supported; then
        "$ALERT_PY" -m krepis.alerts clear \
            --message "$msg" \
            --identity-key "$key" \
            --source box-health \
            --no-sns --no-telegram </dev/null \
            || echo "box_health: clear log-record failed for key=$key (recovery not recorded in alert log)" >&2
    fi
    return 0
}

# DEFINED HERE, NOT BESIDE publish_problems, because bash is linear:
# console_route_fallback calls it and finalize_alert_lifecycle is called from
# the two all-healthy EARLY EXITS, hundreds of lines above the tier partition.
# A definition below those call sites is a `command not found` waiting for the
# first run whose console is unavailable — invisible to `bash -n`, which parses
# without executing. test_the_helpers_are_defined_before_their_first_call_site
# pins the ordering.
# publish_page SEVERITY DEDUP_MIN DKEY MSG PROBLEM_COUNT — the krepis publish.
#
# Split out of publish_problems so console_route_fallback can send a deferred
# page through the IDENTICAL call rather than a second copy of it. A fallback
# that publishes by a different route is not proof the route still works.
publish_page() {
    local severity="$1" dedup_min="$2" dkey="$3" msg="$4" count="$5"
    # $6, when given, is the key krepis DEDUPS on; it never changes the identity
    # key the lifecycle (opened / still_open / clear) is recorded under. See
    # timer_failure_send_key (alpha-engine-config-I14071).
    local dedup_dkey="${6:-$3}"
    # $7, when "console_only", sends the page to the alert bus and log WITHOUT a
    # Telegram message (krepis `--destination console_only`). Only
    # finalize_alert_lifecycle passes it, and only after the console envelope
    # naming the finding was written.
    local route="${7:-}"
    local _route=()
    if [ "$route" = "console_only" ]; then
        _route=(--destination console_only --console-artifact "$CONSOLE_ARTIFACT")
    fi
    # krepis.alerts is the canonical CLI (config#1649): nousergon_lib.alerts is a
    # re-export shim since lib v0.66.0 — guard-less under `python -m` on 0.81.0
    # (silent exit-0 no-op, the config#1646 class). Invoke the real module.
    # A FAILED CRITICAL PUBLISH IS THE ONE THING THE CLOUDWATCH BACKSTOP EXISTS
    # FOR (alpha-engine-config-I8035), so it is counted here rather than only
    # written to the journal. Counted in LINES, not in calls: one failed call
    # can carry several findings, and the metric answers "how many confirmed
    # criticals did nobody get told about", not "how many publishes failed".
    # Lower tiers are journal-only as before — a warning that fails to publish
    # is still on the console via emit_hygiene_envelope.
    #
    # LIFECYCLE (alpha-engine-config-I8105). `--state` says whether this page
    # opens the condition or repeats one the previous tick already carried;
    # `--identity-key` is what the later clear will reference. The identity is
    # the dedup key deliberately: krepis treats identity_key as correlation
    # ONLY and never feeds it back into the dedup check, so the clear can name
    # a page whose dedup marker is still live without suppressing itself.
    local _state
    _state=$(alerted_state_lifecycle "$dkey")
    # Empty-safe expansion: this script is asserted to run under macOS bash 3.2,
    # where a bare "${arr[@]}" on an empty array is an unbound-variable error
    # under `set -u`.
    local _lifecycle=()
    if krepis_publish_lifecycle_args; then
        _lifecycle=(--state "$_state" --identity-key "$dkey")
    fi
    # No class on the channel fallback: that page is the INVARIANT below
    # (console_route_fallback), and a row must never turn it back into "stored".
    local _class=()
    if [ "$severity" = "critical" ] && [ -z "${BOX_HEALTH_CHANNEL_FALLBACK:-}" ] && krepis_alert_class_arg; then
        _class=(--alert-class "$(box_health_alert_class "$dkey")")
    fi
    if ! "$ALERT_PY" -m krepis.alerts publish \
        --message "$msg" \
        --severity "$severity" \
        --source box-health \
        --dedup-key "$dedup_dkey" \
        --dedup-window-min "$dedup_min" \
        ${_lifecycle[@]+"${_lifecycle[@]}"} \
        ${_class[@]+"${_class[@]}"} \
        ${_route[@]+"${_route[@]}"} </dev/null; then
        echo "box_health: $severity publish failed" >&2
        if [ "$severity" = "critical" ]; then
            UNALERTED_CRITICALS=$((UNALERTED_CRITICALS + count))
        fi
        return 1
    fi
    return 0
}

# console_route_fallback — THE INVARIANT (alpha-engine-config-I7857).
#
# Called when the console envelope could not be published. Everything this run
# routed away from the channel goes to the channel now, exactly as it would
# have gone before this change, and says so on stderr. A route whose failure
# mode is "nothing was sent" is a silent swallow wearing a routing decision's
# clothes; this is what makes it a routing decision.
console_route_fallback() {
    # Seen by publish_page (bash dynamic scope): these pages carry no send class.
    local BOX_HEALTH_CHANNEL_FALLBACK=1
    local i=0
    while [ "$i" -lt "${#CONSOLE_PAGE_DKEY[@]}" ]; do
        publish_page "${CONSOLE_PAGE_SEV[$i]}" "${CONSOLE_PAGE_WIN[$i]}" \
            "${CONSOLE_PAGE_DKEY[$i]}" "${CONSOLE_PAGE_MSG[$i]}" \
            "${CONSOLE_PAGE_COUNT[$i]}" "${CONSOLE_PAGE_SENDKEY[$i]}"
        i=$((i + 1))
    done
    i=0
    while [ "$i" -lt "${#DEFERRED_PAGE_DKEY[@]}" ]; do
        publish_page "${DEFERRED_PAGE_SEV[$i]}" "${DEFERRED_PAGE_WIN[$i]}" \
            "${DEFERRED_PAGE_DKEY[$i]}" "${DEFERRED_PAGE_MSG[$i]}" \
            "${DEFERRED_PAGE_COUNT[$i]}"
        i=$((i + 1))
    done
    i=0
    while [ "$i" -lt "${#CONSOLE_CLEAR_KEYS[@]}" ]; do
        # Only NOW may this count: the clear has reached neither surface.
        publish_channel_clear "${CONSOLE_CLEAR_KEYS[$i]}" "${CONSOLE_CLEAR_MSGS[$i]}" \
            || UNPUBLISHED_CLEARS=$((UNPUBLISHED_CLEARS + 1))
        i=$((i + 1))
    done
}

# publish_unpublished_clears COUNT — the series that makes a missing
# terminator visible. Zero is published too, on every run: a gauge that only
# appears when it is non-zero cannot be distinguished from a dead emitter, and
# this file already refuses that shape for publish_verdict.
# Journal-only since 2026-10-09 (journal_gauge, alpha-engine-config-I11792).
publish_unpublished_clears() {
    journal_gauge health_clears_unpublished "${1:-0}"
}

# finalize_alert_lifecycle — diff, emit the clears, persist the new prior.
#
# CALLED ON EVERY EXIT PATH INCLUDING THE CLEAN ONE, and the clean one is the
# whole point: an all-healthy tick is precisely when yesterday's page ended.
# Wiring this only into the problems path would leave the most common recovery
# — the box going green — the one case that still emits nothing.
#
# TAKES THE CONSOLE LINES AND EMITS THE ENVELOPE ITSELF (I9044). The two used to
# be separate calls at each of the three exit paths, in that order. They are one
# call now because the ORDER IS LOAD-BEARING and a pair can be half-copied to a
# fourth exit path: the clears must be diffed before the envelope is rendered
# (the envelope carries them), the envelope's outcome must be known before the
# fallback can run, and health_clears_unpublished must be published after the
# fallback or it reports a count taken before the last attempt.
#
# alerted_state_write runs AFTER the envelope, not before: publish_page derives
# `--state` from alerted_state_prior, and a fallback publish against an
# already-rewritten state file would call every opening page a repeat.
# krepis_supports_console_only — does the INSTALLED krepis take
# `destination`/`console_artifact`? Same signature probe as
# krepis_supports_publish_lifecycle, for the same reason: a pin lagging this
# call site must degrade to the channel, never to a page nobody received.
krepis_supports_console_only() {
    "$ALERT_PY" -c 'import inspect, krepis.alerts as a; raise SystemExit(0 if {"destination", "console_artifact"} <= set(inspect.signature(a.publish).parameters) else 1)' \
        </dev/null >/dev/null 2>&1
}

# The durable surface a console_only page names (krepis requires one): the
# fleet-check envelope emit_box_health_hygiene.py writes, check id
# box_health_hygiene, which carries every console-routed line this run.
CONSOLE_ARTIFACT="fleet_check_result:box_health_hygiene"

# publish_console_pages — the console envelope was written; publish each
# console-routed page to the alert bus and alert log (the evening sweep's
# `[Alert fix]` plan lines read that log, alpha-engine-config-I14944) with no
# Telegram message. A krepis without the destination parameter gets the
# channel instead, and says so.
publish_console_pages() {
    [ "${#CONSOLE_PAGE_DKEY[@]}" -gt 0 ] || return 0
    local route="console_only" i=0
    if ! krepis_supports_console_only; then
        echo "box_health: installed krepis has no console_only destination — sending ${#CONSOLE_PAGE_DKEY[@]} page(s) to the channel" >&2
        route=""
        # The channel stands in for the console here too: no send class.
        local BOX_HEALTH_CHANNEL_FALLBACK=1
    fi
    while [ "$i" -lt "${#CONSOLE_PAGE_DKEY[@]}" ]; do
        publish_page "${CONSOLE_PAGE_SEV[$i]}" "${CONSOLE_PAGE_WIN[$i]}" \
            "${CONSOLE_PAGE_DKEY[$i]}" "${CONSOLE_PAGE_MSG[$i]}" \
            "${CONSOLE_PAGE_COUNT[$i]}" "${CONSOLE_PAGE_SENDKEY[$i]}" "$route" || true
        i=$((i + 1))
    done
}

finalize_alert_lifecycle() {
    local hygiene_lines="${1:-}"
    local prior console_lines
    prior=$(alerted_state_prior)
    publish_clears "$prior" "$ALERTED_NOW"

    console_lines=$(printf '%s\n%s' "$hygiene_lines" "${CONSOLE_ROUTED_LINES%$'\n'}" \
        | grep -v '^$' || true)
    if ! emit_hygiene_envelope "$console_lines"; then
        echo "box_health: console route unavailable — falling back to the channel for ${#DEFERRED_PAGE_DKEY[@]} page(s) and ${#CONSOLE_CLEAR_KEYS[@]} clear(s)" >&2
        console_route_fallback
    else
        publish_console_pages
    fi

    alerted_state_write "$ALERTED_NOW"
    publish_unpublished_clears "$UNPUBLISHED_CLEARS"
}

# snapshot_problems — run the full check ONCE, printing one problem per line.
# No shared state; the caller samples it repeatedly and keeps the intersection.
# http_liveness_problems — emit a problem line per service that is listening
# but not answering. Its own function, not an inline block, so
# tests/test_box_health_http_liveness.py can extract and RUN it against real
# servers: a loop proven only by reading it is a loop nobody has run.
http_liveness_problems() {
    # ── HTTP liveness (alpha-engine-config-I6262) ──────────────────────────
    #
    # A LISTENING PORT IS NOT LIVENESS. The socket is bound by the kernel and
    # stays bound while the server behind it answers nothing at all, so the
    # port loop in snapshot_problems passes throughout the failure it most
    # needs to catch.
    #
    # Measured, 2026-08-03: vires.service sat wedged for ~18 minutes — pinned
    # at its cgroup MemoryHigh and stalled >50% of wall-clock on reclaim.
    # `curl -m 20 http://127.0.0.1:8530/health` from ON THE BOX returned 000
    # after timing out, while `systemctl is-active` said active, port 8530
    # was listening, and four consecutive ticks of this watchdog reported no
    # port problem. The outage was found by a human using the app.
    #
    # THE PREDICATE IS "DID IT ANSWER", NOT "DID IT RETURN 200". Measured on
    # this box the same day: of the thirteen HTTP ports, seven answer 200 on a
    # health route, five answer 404 on every candidate path (the Next.js apps
    # and nous-ergon-live serve under base paths), and nousergon-auth answers
    # 400 to a bare GET. All twelve are healthy. Requiring 200 would have
    # paged on five services that were working perfectly, which is how a check
    # gets tuned out. A wedged server is distinguishable without that: curl
    # reports http_code 000 because no status line ever arrived.
    #
    # Known limit, stated rather than implied: this cannot see a server that
    # answers a cheap route while its real work is blocked (an exhausted
    # worker pool behind a static handler). Catching that needs a per-service
    # deep health route, which is a bigger change than the hole it closes.
    #
    # WHERE A DECLARED health_check_path CHANGES THE PREDICATE
    # (alpha-engine-config-I10228). The status-agnostic rule above is
    # deliberately weak for `/` because most services here answer a bare GET
    # with something other than 200 while genuinely healthy (five 404s, one
    # 400, measured 2026-08-03). It stops being the right rule once a service
    # DECLARES a real health route: the egress proxy's `/__proxy_health__`
    # answers version, DLP self-test verdict and the block-rate SLI, and
    # `/` on that same process answers 404 for every request whatsoever — so
    # probing `/` and reading a 404 as liveness never once observed the route
    # that actually says whether the proxy works. Measured on
    # i-09b539c844515d549: 22,322 lines in llm-egress-proxy-8971.log over
    # 21 days, zero POSTs, zero CONNECTs — the watchdog's own `GET / 404`
    # liveness checks were the ENTIRE traffic that port ever saw. A unit with
    # a declared path is therefore held to that path answering 200; a unit
    # without one keeps the original status-agnostic rule exactly as before.
    #
    # Requires the manifest: the unit->port pairing lives there. The bare
    # SERVICES/PORTS arrays are two independent lists, NOT index-aligned (the
    # fallback block at the top of this file had signal.service sitting
    # opposite mnemon's port for months, harmlessly, because nothing paired
    # them). Pairing them by index here would name the wrong service in an
    # alert, so this check runs only against the generated map. MANIFEST_OK=0
    # is already reported loudly elsewhere.
    if [ "${MANIFEST_OK:-0}" -eq 1 ] && [ "${#SERVICE_PORT[@]}" -eq 0 ]; then
        # A manifest rendered by the pre-I6262 generator has no map, so this
        # check would cover nothing while appearing to run. Absence of a
        # signal is not health — say so instead of inheriting the silence.
        echo "watchdog: manifest carries no SERVICE_PORT map — HTTP liveness is UNMONITORED (re-run install-box-health.sh)"
    elif [ "${MANIFEST_OK:-0}" -eq 1 ]; then
        local unit port code scheme insecure path
        for unit in "${!SERVICE_PORT[@]}"; do
            [ "$unit" = dashboard.service ] && continue
            if declare -F workload_is_paused >/dev/null && workload_is_paused "$unit"; then
                continue
            fi
            port="${SERVICE_PORT[$unit]}"
            # 443 is nginx terminating TLS with the Cloudflare origin cert,
            # which does not validate against 127.0.0.1 — -k, because this is
            # a liveness probe over loopback, not a certificate check.
            scheme=http; insecure=()
            if [ "$port" = "443" ]; then scheme=https; insecure=(-k); fi
            # Declared route wins; `/` is the default for every unit this
            # map does not name (see SERVICE_HEALTH_PATH's declaration above).
            path="${SERVICE_HEALTH_PATH[$unit]:-/}"
            # NO `|| echo 000` here: -w '%{http_code}' ALREADY prints 000 when
            # the transfer fails, so appending a fallback yields "000000",
            # which matches nothing and silently disarms the check. That is
            # what the first version of this did, and it passed every fixture
            # test of the predicate — the defect lived in the pairing between
            # the predicate and its caller, so only running the real function
            # exposed it (test_shipped_function_names_the_wedged_service).
            code=$(curl -s "${insecure[@]}" -m "$HTTP_PROBE_TIMEOUT" \
                       -o /dev/null -w '%{http_code}' \
                       "${scheme}://127.0.0.1:${port}${path}" 2>/dev/null) || code=""
            [ -n "$code" ] || code=000   # curl absent or killed outright
            if [ "$path" = "/" ]; then
                # The original status-agnostic rule. Any status line means
                # the server is answering. 000 means it accepted the
                # connection (or not) and never replied inside the timeout —
                # the wedge.
                if [ "$code" = "000" ]; then
                    echo "service not answering HTTP within ${HTTP_PROBE_TIMEOUT}s: $unit"
                fi
            else
                # A declared health route makes 200 the bar, not "answered at
                # all" — the whole reason a service earns this branch is that
                # its bare `/` answering something is not evidence of health.
                # 000 still gets its own line: a wedge on a declared route is
                # the same finding as a wedge on `/`, and collapsing it into
                # the "did not return 200" text below would bury the wedge
                # among ordinary 4xx/5xx responses from a route that answered
                # but disagreed.
                if [ "$code" = "000" ]; then
                    echo "service not answering HTTP within ${HTTP_PROBE_TIMEOUT}s: $unit"
                elif [ "$code" != "200" ]; then
                    echo "declared health route did not answer 200: $unit (path=$path, code=$code)"
                fi
            fi
        done
    fi
}

# check_morning_signal_sync_drift — detect the MISSING EFFECT of a failed
# morning-signal git sync, not the failed event itself (alpha-engine-
# config-I8990).
#
# WHY THIS EXISTS. morning-signal.service and morning-signal-bakeoff.service
# invoke morning-signal-sync.sh via `ExecStartPre=-` — deliberately kept
# failure-tolerant (episode generation must never be skipped by a transient
# sync blip; see those units' headers). So when a sync fails past its own
# 5-attempt retry, systemd ignores the exit status: the unit starts anyway
# on whatever code was already on disk, produces a normal-looking signal,
# and exits 0. `Result=success` afterwards, so classify_timer_staleness
# above sees a healthy unit. Nothing anywhere said the run was stale — this
# is that "nothing".
#
# READ-ONLY AGAINST THE SHARED CHECKOUT, ON PURPOSE. metron's deploy_drift.py
# (the fleet's reference for this pattern) calls `git fetch` on the box's
# OWN checkout to learn origin/main's SHA — which writes
# refs/remotes/origin/main, i.e. it is itself an unflocked git WRITER against
# a checkout other writers touch. That is exactly the incident class
# git-sync-lock.sh exists to close (alpha-engine-config incident 2026-08-27
# 20:07 UTC: two unlocked writers raced that same ref's compare-and-swap and
# a commit sat undeployed for five hours). `git ls-remote` makes a bare
# network query and updates no local ref at all, so this check can run
# every 10 minutes without ever taking $GIT_SYNC_LOCK or racing the sync
# script — it is not a writer and needs no lock.
#
# THE STATE FILE IS THE PRIMARY SIGNAL, NOT A HEAD-VS-REMOTE COMPARISON
# ALONE. morning-signal runs on a schedule (once daily), so HEAD legitimately
# trails a same-day origin/main push until the next scheduled sync — that is
# normal lag, not a defect, and alerting on it would repeat metron
# deploy_drift's own grace-window reasoning for no benefit here (this box
# has no other way to know when the NEXT scheduled sync is due). What
# morning-signal-sync.sh's state file gives that a bare comparison cannot is
# a definitive, immediate "this specific attempt failed" — SYNC_OK=0 is
# reported the moment it is recorded, no grace window needed, because it is
# not an inference from staleness, it is the sync script's own verdict on
# itself.
#
# UNMEASURED IS NOT HEALTHY. No checkout, no state file, or a state file
# whose fields do not parse all report as `watchdog:` (warning) — never
# silence and never folded into "no drift found" — principles.md section 7.
check_morning_signal_sync_drift() {
    local checkout_dir="$MORNING_SIGNAL_CHECKOUT_DIR"
    [ -d "$checkout_dir" ] || return 0   # not installed on this box

    if ! command -v git_sync_state_path >/dev/null 2>&1; then
        echo "watchdog: morning-signal drift check cannot run — git_sync_state_path is undefined (git-sync-lock.sh not installed alongside box_health.sh)"
        return 0
    fi

    local state_path
    state_path="$(git_sync_state_path "$checkout_dir")"

    if [ ! -f "$state_path" ]; then
        # `notice:`, NOT `watchdog:`, and the difference is a real one that was
        # measured rather than reasoned about.
        #
        # `watchdog:` classifies as `warning`, which PUBLISHES to krepis.alerts
        # — silently in-channel, but it still lands in the thread Brian reads.
        # This branch is true for every box_health tick between the moment
        # morning-signal-sync.sh is installed and the moment the first timer
        # fires. Measured on i-09b539c844515d549 at 03:40 UTC 2026-08-28, with
        # this detector freshly deployed: the state file did not exist, and
        # morning-signal.timer's next elapse was 11:00 UTC — 7.5 hours, at a
        # 10-minute cadence, so roughly 45 published lines about a condition
        # that is not a fault. That is precisely the traffic this whole class
        # of work exists to remove, and shipping it inside the fix would have
        # been the joke telling itself.
        #
        # A state file that is missing because nothing has run YET is absence of
        # evidence, exactly like the run-in-flight case classify_timer_staleness
        # already carries rather than re-derives. The `info` tier does not
        # publish, and emit_hygiene_envelope still renders it on the console on
        # every run with its age — so a state file still missing in a week is
        # plainly visible where a standing condition belongs (principles.md §7:
        # a component emitting nothing is unobserved, not healthy), and absent
        # from the channel where a changing one does.
        #
        # The failure this does NOT weaken: once a sync HAS run, SYNC_OK=0 and
        # the stale-state branch below both stay at their existing tiers.
        echo "notice: morning-signal sync state not yet recorded (${state_path}) — morning-signal-sync.sh has not run since it was installed; expected until the next morning-signal.timer / -pull.timer elapse"
        return 0
    fi

    local sync_ok head_sha synced_at
    sync_ok=$(awk -F= '$1=="SYNC_OK"{print $2; exit}' "$state_path" 2>/dev/null)
    head_sha=$(awk -F= '$1=="HEAD_SHA"{print $2; exit}' "$state_path" 2>/dev/null)
    synced_at=$(awk -F= '$1=="SYNCED_AT"{print $2; exit}' "$state_path" 2>/dev/null)

    if [ -z "$sync_ok" ] || [ -z "$synced_at" ] || ! [ "$synced_at" -eq "$synced_at" ] 2>/dev/null; then
        echo "watchdog: morning-signal sync state at ${state_path} is malformed"
        return 0
    fi

    local now age_min
    now=$(date +%s)
    age_min=$(( (now - synced_at) / 60 ))
    [ "$age_min" -lt 0 ] && age_min=0

    if [ "$age_min" -gt "$MORNING_SIGNAL_DRIFT_STATE_STALE_MIN" ]; then
        echo "watchdog: morning-signal sync state at ${state_path} is $(human_age "$age_min") old — neither morning-signal.timer nor morning-signal-pull.timer appears to have run"
        return 0
    fi

    if [ "$sync_ok" = "0" ]; then
        echo "morning-signal stale: last sync attempt FAILED $(human_age "$age_min") ago — the service still starts on whatever was already checked out (${head_sha:-unknown}), by design (ExecStartPre=-, see alpha-engine-config-I8990)"
        return 0
    fi

    # SYNC_OK=1 but old enough that a fresh daily sync should have superseded
    # it — verify the effect independently rather than trusting the script's
    # own self-report indefinitely (the metron deploy_drift lesson: detect
    # the missing EFFECT, never the missing event). `ls-remote` is a bare
    # network query — it writes no local ref, so it cannot race the sync
    # script's flock and needs none of its own.
    if [ "$age_min" -gt "$MORNING_SIGNAL_DRIFT_VERIFY_GRACE_MIN" ]; then
        local remote_sha
        remote_sha=$(git -C "$checkout_dir" ls-remote origin refs/heads/main 2>/dev/null | cut -f1)
        if [ -z "$remote_sha" ]; then
            echo "watchdog: morning-signal drift check could not reach origin (ls-remote empty) — last known-good sync landed on ${head_sha:-unknown} $(human_age "$age_min") ago"
            return 0
        fi
        if [ "$head_sha" != "$remote_sha" ]; then
            echo "morning-signal stale: last sync REPORTED success $(human_age "$age_min") ago landing on ${head_sha:-unknown}, but origin/main is now ${remote_sha} and no sync has run since — check whether morning-signal.timer/-pull.timer are still firing"
        fi
    fi
}

# check_alert_drain_liveness — emit a problem line if the Overseer alert-drain
# is SCHEDULED-OFF or hung, rather than merely dead. Its own function, not an
# inline block, for the same reason http_liveness_problems is: extractable and
# directly runnable by tests/test_box_health_alert_drain_liveness.py.
#
# WHY THIS EXISTS (alpha-engine-config-I7858). The existing
# alpha-engine-alert-drain-liveness-probe (nousergon-data) relaunches a DEAD
# spot box on EC2 instance-terminated / spot-interruption events. It has no
# opinion on a drain that never launches at all (the four
# alpha-engine-alert-drain-*utc EventBridge schedules were DISABLED under the
# 2026-08-07 pause, #6984, for 14 days with nothing paging on it — re-enabled
# 2026-08-21) or one that launches, runs, and exits `success` without doing
# anything (a silent consumption bug). This check is that missing backstop,
# independent of how the I7858 `warning`-tier routing question itself was
# resolved (#758 answered it by reclassifying the dominant offender to `info`
# rather than moving the whole tier off channel — this check stands on its
# own regardless: the alert-drain's liveness was never covered either way).
#
# WHY THIS READS _control/completed/, NOT SQS QUEUE DEPTH DIRECTLY. This
# box's IAM role (alpha-engine-dashboard-role) has broad read access to
# s3://alpha-engine-research (the `alpha-engine-research-access` policy) and
# no SQS or EventBridge Scheduler permissions at all — granting those is an
# IAM change, which belongs to nous-ergon-ops, not this repo (repository-
# tiering-policy). The drain already writes a completion marker to
# `overseer/_control/completed/alert-drain-<run_id>.json` on every run
# (`{"state":"success","rc":0,"run_id":...,"at":...}`) using credentials this
# box does not need to duplicate. A schedule that is disabled, or a run that
# hangs past its own 3h watchdog, both manifest identically here: no fresh
# completed marker. That does not distinguish "scheduled-off" from "hung"
# from "crashed", but the remedy for a human is the same investigation either
# way, and the existing spot-liveness probe already owns the death case.
#
# THE SECOND FAILURE MODE, AND HOW IT IS COVERED (alpha-engine-config-I8108).
# A run that fires on schedule, runs, and exits `{"state":"success","rc":0}`
# after reading ZERO messages from a genuinely non-empty queue is a consumption
# bug, not a scheduling one, and the staleness check above cannot see it — the
# marker lands on time. Alerting on `ingested == 0` alone is not the answer
# either: zero is also the correct, common reading for a quiet 6-hour window,
# and paging on every calm cycle is how a check gets ignored.
#
# Separating the two needs the queue's depth at run start, which this box's
# role cannot read (S3 on alpha-engine-research, no SQS, no Scheduler). So the
# PRODUCER publishes both halves into the completion marker: `queue_depth_before`
# (read from SQS by alert_drain_run.sh BEFORE the agent starts) and `ingested`
# (counted by the deterministic ingest wrapper's working-state file, not taken
# from the ledger the agent wrote). Neither passes through the agent's
# judgement, so this is not the drain grading its own homework — and it needs no
# IAM grant, which overseer-policy section 8 makes a never-autonomous change.
#
# UNMEASURED IS NOT HEALTHY. A marker with no `queue_depth_before`, no
# `ingested`, or an unparseable one reports as a `watchdog:` finding (warning) —
# never silence, and never folded into the critical the drain owns. "Could not
# check" and "checked and fine" are different answers and this check never
# collapses them; principles.md section 7 — no data is never rendered as green.
# alert_drain_declared_state — `disabled` / `enabled` / `mixed` / `unknown`.
#
# READS THE FACT, NOT THE DECLARATION. `automation_pause.json` in nousergon-data
# is the declaration and this box cannot read it (private repo, no checkout
# here); `automation_pause.py --check` already asserts declaration-vs-fact in
# both directions and is the right owner of that comparison. What this box
# needs is only the fact: are the schedules off. So there is no second copy of
# the manifest here to drift.
#
# UNKNOWN IS NOT ENABLED AND NOT DISABLED. A GetSchedule that fails — IAM
# drift, throttle, a renamed schedule — returns `unknown`, which reports as a
# `watchdog:` finding rather than defaulting to either side. Defaulting to
# `enabled` would page on every IAM hiccup; defaulting to `disabled` would
# silence a genuinely hung drain the moment this call broke. principles.md
# section 7: "could not check" and "checked and fine" are different answers.
alert_drain_declared_state() {
    local n st enabled=0 disabled=0 unknown=0
    for n in $ALERT_DRAIN_SCHEDULE_NAMES; do
        st=$(aws scheduler get-schedule --name "$n" --query State --output text 2>/dev/null)
        case "$st" in
            ENABLED)  enabled=$((enabled + 1)) ;;
            DISABLED) disabled=$((disabled + 1)) ;;
            *)        unknown=$((unknown + 1)) ;;
        esac
    done
    if [ "$unknown" -gt 0 ]; then
        echo unknown
    elif [ "$enabled" -gt 0 ] && [ "$disabled" -gt 0 ]; then
        echo mixed
    elif [ "$disabled" -gt 0 ]; then
        echo disabled
    else
        echo enabled
    fi
}

check_alert_drain_liveness() {
    local latest
    latest=$(aws s3api list-objects-v2 \
                 --bucket "$OVERSEER_RESEARCH_BUCKET" \
                 --prefix "overseer/_control/completed/alert-drain-drain-" \
                 --query "reverse(sort_by(Contents,&LastModified))[0].[Key,LastModified]" \
                 --output text 2>/dev/null)
    if [ -z "$latest" ] || [ "$latest" = "None" ]; then
        # A listing failure (network, throttle, IAM drift) is indistinguishable
        # from "no runs ever completed" at this call site. Both are watchdog
        # malfunctions worth a human looking at, same class as the df/timer
        # probes above — reported distinctly, not silently skipped and not
        # escalated to the drain's own critical (that would blame the drain
        # for this box's S3 access, not the drain's own health).
        echo "watchdog: cannot read alert-drain completion markers (S3 list failed or empty)"
        return 0
    fi
    local last_epoch now_epoch age_h
    last_epoch=$(date -d "$(printf '%s' "$latest" | awk '{print $2}')" +%s 2>/dev/null)
    if [ -z "$last_epoch" ]; then
        echo "watchdog: cannot parse alert-drain completion timestamp: $latest"
        return 0
    fi
    now_epoch=$(date +%s)
    age_h=$(( (now_epoch - last_epoch) / 3600 ))
    local key
    key=$(printf '%s' "$latest" | awk '{print $1}')
    if [ "$age_h" -ge "$ALERT_DRAIN_MAX_STALENESS_H" ]; then
        # EVERY string below is STATIC — no age, no key (alpha-engine-config-
        # I8678). Both move between ticks, and publish_clears derives this
        # tier's identity key from the problem SET, so "a set that changed at
        # all is a different page": an interpolated age made every hour open a
        # new condition and end the previous one, emitting one CRITICAL *and*
        # one RESOLVED per hour for as long as the condition stood. Exactly the
        # reasoning that kept computed relative age out of the timer identity
        # key (alpha-engine-config-I7677) and out of the sibling I8108 arm
        # below. The moving numbers go to the journal, which is where the
        # operator reads them anyway.
        local sched_state
        sched_state=$(alert_drain_declared_state)
        # "scheduled-off or hung" is TWO answers and this used to page for
        # both. Brian ruling 2026-08-26 (alpha-engine-config-I8679): "i don't
        # want to be paged with box health at all if there is no issue." A
        # drain that is off because he turned it off is not an issue; a drain
        # that is on and not completing is.
        case "$sched_state" in
            disabled)
                # `notice:` -> info -> emit_hygiene_envelope ONLY. It never
                # reaches krepis.alerts, and it renders on the console on every
                # run including clean ones, with the finding's own age. Not
                # deleted, not silenced: principles.md section 7 — a paused
                # producer renders as an aged, visibly-not-green row, never as
                # nothing.
                if [ "$age_h" -ge $(( ALERT_DRAIN_PAUSE_REVIEW_DAYS * 24 )) ]; then
                    echo "notice: alert-drain declared off past its review bound — the pause is now a decision owed, see alpha-engine-config-I8679"
                else
                    echo "notice: alert-drain not consuming because it is DECLARED OFF — all four schedules DISABLED by ruling, see alpha-engine-config-I8679"
                fi
                ;;
            enabled)
                # The genuine finding this check was built for: the drain is
                # SUPPOSED to be running and no completed marker has appeared.
                echo "alert-drain not consuming: no completed run within the staleness bound while all four schedules are ENABLED — hung or crashed, see alpha-engine-config-I7858"
                ;;
            mixed)
                echo "watchdog: alert-drain schedules disagree — some ENABLED, some DISABLED, so the drain is neither paused nor running (detail in journal), see alpha-engine-config-I8679"
                ;;
            *)
                echo "watchdog: cannot read alert-drain schedule state (scheduler:GetSchedule failed or IAM drift) — paused-vs-hung is unmeasured, see alpha-engine-config-I8679"
                ;;
        esac
        # A stale marker already says everything; asserting on its stale
        # contents too would double-report one condition.
        return 0
    fi

    # ── consumption assertion (alpha-engine-config-I8108) ────────────────────
    local marker
    marker=$(aws s3 cp "s3://${OVERSEER_RESEARCH_BUCKET}/${key}" - 2>/dev/null)
    if [ -z "$marker" ]; then
        echo "watchdog: cannot read the alert-drain completion marker body (consumption unverified)"
        return 0
    fi
    # A canary drill deliberately never touches the queue — asserting on its
    # counts would page on every successful drill.
    case "$marker" in
        *'"state":"drill'*) return 0 ;;
    esac

    # Parsed with grep rather than a JSON reader on purpose: this function's
    # only dependencies today are aws/awk/date, and adding an interpreter adds
    # a "the check could not run" path to a check whose entire job is to be the
    # backstop. Safe because ANY parse miss falls through to the UNMEASURED
    # branch below — the failure direction is loud, never green.
    local depth ingested
    # [[:space:]]* after each colon: the PRODUCER's ingested-counts half comes
    # straight out of Python's `json.dumps(...)` (alert_drain_ingest.py
    # ingested-counts), whose DEFAULT separators are ", " and ": " — a space
    # after the colon. Measured 2026-08-26 on a real marker:
    # `"ingested":{"queue": 8, "fallback": 0}`. The original no-space pattern
    # never matched that shape, so `ingested` silently extracted empty and
    # every marker with real, non-null consumption read as UNMEASURED
    # (alpha-engine-config-I8108 regression — the exact "checked and fine" vs
    # "could not check" collapse this function exists to prevent, just
    # inverted: real data misread as absent). `queue_depth_before` is written
    # by this script's own printf with no space and would still match either
    # way; the space tolerance costs nothing and guards the same drift there.
    depth=$(printf '%s' "$marker" | grep -Eo '"queue_depth_before":[[:space:]]*[0-9]+' | head -1 | grep -Eo '[0-9]+$')
    ingested=$(printf '%s' "$marker" | grep -Eo '"ingested":\{"queue":[[:space:]]*[0-9]+' | head -1 | grep -Eo '[0-9]+$')
    if [ -z "$depth" ] || [ -z "$ingested" ]; then
        # Covers all three: the producer has not deployed the fields yet, the
        # run could not measure one of them (emitted as JSON null, which is
        # deliberately NOT 0), or the marker shape changed.
        echo "watchdog: alert-drain completion marker carries no queue-depth/ingested measurement (consumption unverified)"
        printf 'box_health: alert-drain marker without I8108 measurement: %s\n' "$key" >&2
        return 0
    fi
    if [ "$depth" -gt 0 ] && [ "$ingested" -eq 0 ]; then
        # STATIC string: the confirm-on-retry intersection matches lines
        # exactly, and depth moves between samples. Numbers go to the journal.
        echo "alert-drain not consuming: last run ingested 0 from a NON-EMPTY intake queue — silent consumption failure, see alpha-engine-config-I8108"
        printf 'box_health: alert-drain %s ingested %s of %s queued\n' "$key" "$ingested" "$depth" >&2
    fi
}

# Pause expectations are evaluated for every declared unit, including units
# outside the in-service budget. An unreadable policy leaves the normal
# availability checks in force.
workload_pause_unit_problems() {
    local unit retired
    if [ "${PAUSE_POLICY_READABLE:-1}" -ne 1 ]; then
        echo "workload pause policy unreadable: cannot verify declared pauses"
    else
        for unit in "${!WORKLOAD_PAUSE_PORTS[@]}"; do
            workload_pause_problems "$unit" ""
        done
    fi

    if retired=$(systemctl show dashboard.service -p ActiveState -p LoadState -p UnitFileState 2>/dev/null); then
        if ! grep -qx 'ActiveState=inactive' <<< "$retired" \
           || ! grep -qxE 'LoadState=(not-found|masked)' <<< "$retired"; then
            echo "retired workload unit reappeared: dashboard.service"
        fi
    else
        echo "retired workload unit state unreadable: dashboard.service"
    fi
}

workload_port_problems() {
    local listening=$1 unit owner port expected conflict
    local -A paused_ports=()
    for unit in "${!WORKLOAD_PAUSE_PORTS[@]}"; do
        port="${WORKLOAD_PAUSE_PORTS[$unit]}"
        expected="${SERVICE_PORT[$unit]:-}"
        if [ -n "$expected" ] && [ "$port" != "$expected" ]; then
            echo "paused workload port conflicts: $unit declares $port, service manifest declares $expected"
        elif [ "$port" != "-" ]; then
            conflict=0
            for owner in "${!SERVICE_PORT[@]}"; do
                if [ "$owner" != "$unit" ] && [ "${SERVICE_PORT[$owner]}" = "$port" ]; then
                    echo "paused workload port conflicts: $unit declares $port, also assigned to $owner"
                    conflict=1
                fi
            done
            # Suppress the expected-listener check only for the same unit/port
            # pair in both declarations. An uncatalogued unit can still drift.
            if [ "$conflict" -eq 0 ] && [ "$port" = "$expected" ]; then
                paused_ports["$port"]=1
            fi
        fi
        if [ "$port" != "-" ] && workload_pause_has_listener "$port" "$listening"; then
            echo "paused workload port listening: $unit ($port)"
        fi
    done

    for port in "${PORTS[@]}"; do
        [ "$port" = 8501 ] && continue
        if [ -z "${paused_ports[$port]:-}" ]; then
            awk -v port="$port" '$4 ~ (":" port "$") { found=1 } END { exit !found }' <<< "$listening" \
                || echo "port not listening: $port"
        fi
    done
    if awk '$4 ~ /:8501$/ { found=1 } END { exit !found }' <<< "$listening"; then
        echo "retired workload port listening: dashboard.service (8501)"
    fi
}

snapshot_problems() {
    # memory headroom
    local mem_avail_mb
    mem_avail_mb=$(awk '/^MemAvailable:/{printf "%d", $2/1024}' /proc/meminfo)
    if [ "${mem_avail_mb:-0}" -lt "$MEM_MIN_MB" ]; then
        echo "low memory: <${MEM_MIN_MB}MB available"
    fi

    # root-disk headroom. Problem strings are STATIC (no live percent) because
    # the confirm-on-retry intersection matches lines exactly — a fluctuating
    # number would never confirm. Exact percent goes to the journal via the
    # emit_metrics tick and the confirmed-problems log line.
    local disk_pct
    disk_pct=$(root_disk_pct)
    if [ -n "$disk_pct" ]; then
        if [ "$disk_pct" -ge "$DISK_CRIT_PCT" ]; then
            echo "disk critical: root >=${DISK_CRIT_PCT}% used"
        elif [ "$disk_pct" -ge "$DISK_WARN_PCT" ]; then
            echo "disk high: root >=${DISK_WARN_PCT}% used"
        fi
    else
        # Fail loud: a broken df probe is a watchdog malfunction, same class as
        # the ss guard below — report distinctly, never silently skip the check.
        echo "watchdog: df probe failed (cannot verify root disk)"
    fi

    # systemd services — active AND enabled checks.
    # A running service that is not `enabled` won't survive a reboot, and
    # nothing detects this until the box comes back without it (observed
    # live 2026-07-27: nousergon-auth was running but `disabled`, lost on
    # first reboot in 53 days — alpha-engine-config-I4790).
    # Alert-only, never auto-enable — a deliberately-disabled unit (e.g.
    # a service being decommissioned) must not be silently re-enabled.
    section_start services
    workload_pause_unit_problems
    local s
    for s in "${SERVICES[@]}"; do
        [ "$s" = dashboard.service ] && continue
        workload_is_paused "$s" && continue
        if systemctl is-active --quiet "$s"; then
            systemctl is-enabled --quiet "$s" || echo "service running but NOT enabled: $s"
        else
            echo "service down: $s"
        fi
    done
    # Release-capped units (Gen's native units): their release gate starts and
    # stops them, so a stopped one is an outage only when it is enabled. A
    # `failed` one is always reported: no gate leaves a unit failed on purpose.
    for s in "${RELEASE_CAPPED[@]}"; do
        workload_is_paused "$s" && continue
        release_capped_problem "$s" "$(systemctl show "$s" -p ActiveState --value 2>/dev/null)" \
            "$(systemctl is-enabled "$s" 2>/dev/null)"
    done

    # Unit identity resolvability.
    #
    # A unit whose User= (or Group=) does not resolve cannot start: systemd
    # fails it at step USER with 217/USER, before ExecStart. The critical
    # property is that this is INVISIBLE to every check above — a service
    # already running when its User= became unresolvable stays `active` and
    # reports healthy right up until something restarts it.
    #
    # That is not hypothetical. On 2026-07-28 thirteen units were given
    # User=svc-<name> for accounts nothing had created (nous-ergon-ops-I155).
    # The five the deploy restarted died immediately; the other eight kept
    # reporting active and would have died on the next restart — which
    # reboot-if-needed.timer makes an unattended, all-at-once event. Nothing
    # here could see the difference between those eight and genuinely healthy
    # services, because "is it running" and "could it start again" are
    # different questions and only the first was ever asked.
    #
    # Cheap enough to be unconditional: one getent per declared service.
    local u g
    for s in "${SERVICES[@]}"; do
        [ "$s" = dashboard.service ] && continue
        workload_is_paused "$s" && continue
        u=$(systemctl show "$s" -p User --value 2>/dev/null)
        classify_identity "$s" User "$u" \
            "$(getent passwd "$u" >/dev/null 2>&1 && echo yes || echo no)"
        g=$(systemctl show "$s" -p Group --value 2>/dev/null)
        classify_identity "$s" Group "$g" \
            "$(getent group "$g" >/dev/null 2>&1 && echo yes || echo no)"
    done

    # Box memory budget: what systemd ACTUALLY loaded vs what budget.yaml
    # declares, plus the observation-quality checks (censored / stale / orphan).
    #
    # WHY THIS IS HERE AT ALL
    # check_memory_budget.py's own docstring says --installed "is the on-box
    # mode, run by box_health.sh". It was not. Verified 2026-07-28: nothing on
    # the box or in CI invoked --installed -- only --declared, from the
    # installer, which checks budget.yaml against ITSELF and can never see the
    # box. So every --installed check (cap drift, uncapped service, and now
    # censored/stale observations and orphan drop-ins) was written, tested, and
    # never executed. A computed signal with no subscriber is not monitoring,
    # and the docstring asserting the integration made it look like one.
    #
    # STATIC problem string, detail to the journal. This is load-bearing: the
    # confirm-on-retry intersection matches lines EXACTLY, and this check's
    # messages carry live byte counts that move between samples ("holds 185 MB
    # (1.7x)"). Emitting them verbatim would produce a problem that can never
    # confirm and therefore never alerts -- a guard that looks wired and is not,
    # which is the same defect this block exists to correct.
    section_end services "${sample_timings:-}"
    section_start budget_installed
    if [ -r "$BUDGET_CHECK" ]; then
        local budget_out budget_rc
        budget_out=$(flock -s "$MEMORY_BUNDLE_ROOT/.lock" "$VENV_PY" "$BUDGET_CHECK" --installed --quiet 2>&1)
        budget_rc=$?
        # Exit code carries the severity, because the two findings are not the
        # same event: 1 = the box is out of budget, 2 = the box is fine and
        # something is degrading our ability to measure it, 3 = the check could
        # not run. Collapsing 1 and 2 into one alert is what made the page rate
        # track bookkeeping instead of health.
        # WHAT WAS FOUND, not where to look for it. check_memory_budget.py
        # emits `box-health-categories: <sorted csv>` on its last stderr line
        # whenever it has a finding -- a closed vocabulary defined beside the
        # message strings themselves (see finding_category there), so the alert
        # names the condition while the moving numbers stay in the journal
        # line below.
        #
        # STILL dedup-stable, which is why this is a category set and not the
        # finding text: the set changes only when the SET OF CONDITIONS
        # changes, which is exactly when a new page is wanted. A live byte
        # count here would re-key every tick and could never confirm.
        #
        # `unreported` when the line is absent. Not a silent fallback to the
        # old wording: an emitter that found something and said nothing about
        # what is a defect in that emitter, and the alert has to be able to
        # show it rather than paper over it with prose.
        local budget_cats
        budget_cats=$(printf '%s\n' "$budget_out" | sed -n 's/^box-health-categories: //p' | tail -1)
        [ -n "$budget_cats" ] || budget_cats="unreported"
        case "$budget_rc" in
            0) ;;
            1) echo "memory budget: BREACH ($budget_cats)" ;;
            2) echo "notice: memory budget observation hygiene ($budget_cats)" ;;
            *) echo "watchdog: memory budget check failed to run (rc=$budget_rc)" ;;
        esac
        if [ "$budget_rc" -ne 0 ]; then
            printf 'box_health: memory budget detail (rc=%s):\n%s\n' "$budget_rc" "$budget_out" >&2
        fi
    else
        # Same class as the df probe below: a check that cannot run is a
        # watchdog malfunction, reported distinctly rather than skipped.
        echo "watchdog: memory budget check missing ($BUDGET_CHECK)"
    fi

    # Manifest presence. Reported as a problem in its own right: running on the
    # fallback list means coverage is frozen at whatever was hardcoded here,
    # which is the drift this mechanism exists to end.
    section_end budget_installed "${sample_timings:-}"
    if [ "${MANIFEST_OK:-0}" -ne 1 ]; then
        echo "watchdog: service manifest missing ($MANIFEST) — using stale fallback list"
    fi

    # Coverage self-check. Any enabled, non-oneshot unit that is neither
    # monitored nor explicitly excluded is NAMED here. This is the guard that
    # stops the list falling behind again: a service added to the box but not
    # to budget.yaml surfaces as an alert instead of going quietly unmonitored.
    # Without it, the failure mode is a green watchdog.
    #
    # Named, not counted. A count says "something is missing" without saying
    # what, and cannot distinguish a new app service from OS plumbing — a
    # count-based version of this check false-alarmed on dbus aliases and the
    # CloudWatch agent when first deployed 2026-07-27.
    # Read once per run, before the samples (UNMONITORED_SERVICES below the
    # function definitions; alpha-engine-config-I15519): two systemctl calls per
    # unit file under /etc/systemd/system, per sample, for a set that cannot
    # change inside the confirmation window.
    local unmonitored="${UNMONITORED_SERVICES:-}"
    if [ -n "${unmonitored:-}" ]; then
        echo "watchdog: unmonitored enabled service(s): ${unmonitored%% } — add to budget.yaml or manifest_exclude"
    fi

    # Timer dead-man. A timer-driven oneshot is correctly `inactive` almost all
    # of the time, so the service/port checks above structurally CANNOT see it
    # die — which is why metron-refresh sat dead for two days after its
    # 2026-07-25 OOM kill with nothing noticing (alpha-engine-config-I4487).
    #
    # Enumerated from unit FILES, not from `systemctl list-timers`, and judged
    # on `systemctl show` properties, not on that table's columns. The table is
    # a human-facing format whose column count varies with timer kind and whose
    # NEXT field is ambiguous (see classify_timer); reading properties is both
    # unambiguous and version-stable. Column $1 of list-unit-files is always
    # the unit name, so enumeration carries no positional fragility.
    #
    # TWO checks run per timer, answering different questions:
    #   classify_timer            — is it scheduled to fire?      (scheduler)
    #   classify_timer_staleness  — did it run, and did it work?  (execution)
    # A job that fires on time and fails every run is invisible to the first
    # and caught only by the second (config-I5209).
    local t props active sub next_real next_mono timer_units _k _v
    local svc last_epoch now_epoch result budget staleness_ok inactive_exit_raw svc_active
    local exec_status journal_tail driver
    # Every service reached by an ENABLED timer this run. The failed-unit
    # backstop at the end of this block subtracts it from systemd's own failed
    # set; see there for why "enabled" and not "installed" is the right test.
    local covered_timer_svcs=""
    local -a _jargs
    now_epoch=$(date +%s)

    # The thresholds live in the generated manifest, so they can be absent for
    # two different reasons and the difference matters. An empty/undeclared map
    # means the manifest predates the thresholds (an installer that did not
    # re-run) — ONE line saying so. Reporting all ~22 timers as individually
    # unmonitored in that state buries the single actionable cause under its
    # own symptoms.
    staleness_ok=1
    if ! declare -p TIMER_MAX_STALENESS >/dev/null 2>&1 \
       || [ "${#TIMER_MAX_STALENESS[@]}" -eq 0 ]; then
        staleness_ok=0
        [ "${MANIFEST_OK:-0}" -eq 1 ] && echo "watchdog: timer dead-man thresholds absent from manifest — re-run install-box-health.sh"
    fi
    section_start timers
    # Enumerated and enablement-filtered once per run (timer_enablement_scan).
    timer_units=""
    [ "${TIMER_UNITS_LISTED:-0}" -eq 1 ] && timer_units="${ENABLED_TIMER_UNITS:-}"
    if [ "${TIMER_UNITS_LISTED:-0}" -ne 1 ]; then
        # Fail loud: an empty enumeration is a watchdog malfunction, not a box
        # with no timers. Silently checking nothing is how this whole class of
        # gap presents as green.
        echo "watchdog: timer enumeration returned no units (cannot verify timers)"
    fi
    # Every property this loop reads, for every timer and then for every
    # service those timers trigger, in TWO `systemctl show` calls per sample
    # instead of up to five per timer (alpha-engine-config-I15519). A unit
    # whose block did not come back is read on its own, exactly as before.
    local _tf_live="" _svc_live="" _t_svc
    local -A _tprops=() _sprops=()
    for t in $timer_units; do
        workload_is_paused "$t" && continue
        _tf_live="${_tf_live}${t} "
    done
    unit_props_load "$_tf_live" ActiveState SubState NextElapseUSecRealtime \
        NextElapseUSecMonotonic LastTriggerUSec Unit
    for _k in "${!UNIT_PROP[@]}"; do _tprops["$_k"]="${UNIT_PROP[$_k]}"; done
    for t in $_tf_live; do
        _t_svc="${_tprops["${t}|Unit"]:-}"
        [ -n "$_t_svc" ] && _svc_live="${_svc_live}${_t_svc} "
    done
    unit_props_load "$_svc_live" Result InactiveExitTimestamp ActiveState
    for _k in "${!UNIT_PROP[@]}"; do _sprops["$_k"]="${UNIT_PROP[$_k]}"; done
    UNIT_PROP=()
    for t in $timer_units; do
        # Bare TEMPLATE units (`foo@.timer`) are not schedulable — only their
        # instances are, and an enabled instance gets its own `foo@bar.timer`
        # row in list-unit-files, so skipping the template loses no coverage.
        # `systemctl show` on a bare template returns nothing, which would
        # otherwise trip the unreadable-state guard below on every run:
        # refresh-policy-routes@.timer did exactly that in pre-merge testing.
        case "$t" in *@.timer) continue ;; esac
        workload_is_paused "$t" && continue  # checked against its declared-off state above
        # A timer that is not enabled is deliberately parked, not broken: the
        # list is already filtered on `is-enabled` (timer_enablement_scan).
        # One show call carries every property both checks need.
        #
        # `--timestamp=unix` is NOT used here: it does not apply to
        # LastTriggerUSec (verified on systemd 252 — the property still renders
        # "Tue 2026-07-28 17:03:35 UTC"), so relying on it silently fed a
        # timestamp string into integer arithmetic. Converted explicitly below.
        if [ -n "${_tprops["${t}|"]+set}" ]; then
            props="ActiveState=${_tprops["${t}|ActiveState"]:-}"$'\n'"SubState=${_tprops["${t}|SubState"]:-}"
            props="${props}"$'\n'"NextElapseUSecRealtime=${_tprops["${t}|NextElapseUSecRealtime"]:-}"
            props="${props}"$'\n'"NextElapseUSecMonotonic=${_tprops["${t}|NextElapseUSecMonotonic"]:-}"
            props="${props}"$'\n'"LastTriggerUSec=${_tprops["${t}|LastTriggerUSec"]:-}"
            props="${props}"$'\n'"Unit=${_tprops["${t}|Unit"]:-}"
        else
            props=$(systemctl show "$t" -p ActiveState -p SubState \
                        -p NextElapseUSecRealtime -p NextElapseUSecMonotonic \
                        -p LastTriggerUSec -p Unit 2>/dev/null)
        fi
        if [ -z "$props" ]; then
            echo "watchdog: cannot read timer state: $t"
            continue
        fi
        # Key-matched, not positional: `systemctl show` makes no ordering
        # guarantee, and a missing key must stay EMPTY rather than silently
        # inheriting the neighbouring property's value.
        active=""; sub=""; next_real=""; next_mono=""; last_raw=""; svc=""
        while IFS='=' read -r _k _v; do
            case "$_k" in
                ActiveState)             active="$_v" ;;
                SubState)                sub="$_v" ;;
                NextElapseUSecRealtime)  next_real="$_v" ;;
                NextElapseUSecMonotonic) next_mono="$_v" ;;
                Unit)                    svc="$_v" ;;
                LastTriggerUSec)         last_raw="$_v" ;;
            esac
        done <<< "$props"
        # A blank ActiveState means the parse failed, NOT that the timer is
        # stopped — report it as a watchdog malfunction instead of paging a
        # false dead-timer (no-silent-fails, and no silent false alarms).
        if [ -z "$active" ]; then
            echo "watchdog: cannot parse timer state: $t"
            continue
        fi
        classify_timer "$t" "$active" "$sub" "$next_real" "$next_mono"

        # Execution-outcome half. Skipped wholesale when the threshold map is
        # unavailable — that condition is already reported once, above.
        [ "$staleness_ok" -eq 1 ] || continue
        budget="${TIMER_MAX_STALENESS[$t]:-}"
        # Result of the unit this timer triggers, not of the timer itself.
        result=""
        if [ -n "$svc" ] && [ -n "${_sprops["${svc}|"]+set}" ]; then
            result="${_sprops["${svc}|Result"]:-}"
        elif [ -n "$svc" ]; then
            result=$(systemctl show "$svc" -p Result --value 2>/dev/null)
        fi
        # Failing-run identity (alpha-engine-config-I7677): only fetched when
        # there IS a triggered service, same guard as Result above.
        inactive_exit_raw=""
        if [ -n "$svc" ] && [ -n "${_sprops["${svc}|"]+set}" ]; then
            inactive_exit_raw="${_sprops["${svc}|InactiveExitTimestamp"]:-}"
        elif [ -n "$svc" ]; then
            inactive_exit_raw=$(systemctl show "$svc" -p InactiveExitTimestamp --value 2>/dev/null)
        fi
        # Convert systemd's human timestamp to epoch. Guarded on non-empty
        # because `date -d ""` returns TODAY'S MIDNIGHT and exits 0 — a
        # never-triggered timer would otherwise acquire a plausible, wrong
        # last-run time and be judged against it. On a parse failure the raw
        # value is passed through deliberately: classify_timer_staleness
        # reports it verbatim rather than evaluating it.
        last_epoch=""
        if [ -n "$last_raw" ]; then
            last_epoch=$(date -d "$last_raw" +%s 2>/dev/null) || last_epoch="$last_raw"
            [ -n "$last_epoch" ] || last_epoch="$last_raw"
        fi
        # ActiveState of the TRIGGERED SERVICE, for the mid-run guard in
        # classify_timer_staleness (alpha-engine-config-I8359). Same guard as
        # Result above: only meaningful when there is a triggered service.
        svc_active=""
        if [ -n "$svc" ] && [ -n "${_sprops["${svc}|"]+set}" ]; then
            svc_active="${_sprops["${svc}|ActiveState"]:-}"
        elif [ -n "$svc" ]; then
            svc_active=$(systemctl show "$svc" -p ActiveState --value 2>/dev/null)
        fi

        # This timer's service is now COVERED — by this check, whatever it
        # concludes. Recorded before the verdict, not after: coverage is a
        # question about whether anything LOOKED, and a healthy unit is as
        # covered as a failing one.
        [ -n "$svc" ] && covered_timer_svcs="${covered_timer_svcs}${svc} "

        # ── driver attribution, on EVERY run ─────────────────────────────────
        #
        # NOT gated on the finding. A driver field that exists only when the
        # alert fires cannot be used to watch a condition build, cannot show
        # that a cause CHANGED between two failures of one unit, and cannot be
        # queried after the fact for a run whose page was deduped. So the
        # classification is written to the journal for every enabled timer on
        # every tick, including `driver=none` for a healthy one — the same
        # contract publish_verdict and publish_unalerted keep, and for the same
        # reason (principles.md section 7: a field that appears only on the bad
        # path is unobserved, not clean).
        #
        # PINNED per failing run, not re-derived every tick
        # (alpha-engine-config-I10723) — see timer_failure_pinned_driver.
        exec_status=""; journal_tail=""; driver="none"
        if [ -n "$svc" ] && [ -n "$result" ] && [ "$result" != "success" ]; then
            # PIN, don't re-derive, when this is a poll of an ALREADY-CLASSIFIED
            # run (alpha-engine-config-I10723). timer_failure_pinned_driver
            # answers empty for a genuinely new run (or the first poll of a new
            # episode), in which case this falls through to the journal read
            # exactly as before.
            driver=$(timer_failure_pinned_driver "$t" "$result" "$inactive_exit_raw" "$(alerted_state_prior)")
            if [ -z "$driver" ]; then
                exec_status=$(systemctl show "$svc" -p ExecMainStatus --value 2>/dev/null)
                # Scoped to the FAILING RUN, not to "the last 40 lines of this
                # unit ever". Two reasons, and the second is load-bearing:
                # correctness (an older, unrelated traceback must not attribute
                # today's failure) and STABILITY — `inactive_exit_raw` does not
                # move until the unit runs again, so the same window is read on
                # every tick and the label cannot flap under a byte-exact
                # confirm-on-retry intersection.
                if command -v journalctl >/dev/null 2>&1; then
                    _jargs=(-u "$svc" -n 40 --no-pager -o cat)
                    [ -n "$inactive_exit_raw" ] && _jargs+=(--since "$inactive_exit_raw")
                    journal_tail=$(journalctl "${_jargs[@]}" 2>/dev/null)
                else
                    # Distinct from "the unit left no journal record". One is a
                    # finding about the unit, the other about this box's tooling,
                    # and collapsing them would let a broken probe read as evidence.
                    journal_tail=""
                    echo "watchdog: journalctl unavailable — timer failure drivers cannot be attributed"
                fi
                driver=$(timer_failure_driver "$result" "$exec_status" "$journal_tail")
            fi
        fi

        classify_timer_staleness "$t" "$now_epoch" "$last_epoch" "$budget" "$result" \
            "$inactive_exit_raw" "$next_real" "$svc_active" "$(alerted_timer_finding "$t")" \
            "$driver"
    done

    section_end timers "${sample_timings:-}"
    section_start failed_units
    # ── failed-unit backstop (a failed unit NO enumeration in this file reaches) ──
    #
    # THE DEFECT THIS CLOSES, and it is the worst class this file can carry:
    # not noise, but a unit that is failing right now and that box_health.sh
    # cannot see at all. Detection blindness outranks the defects it hides.
    #
    # Every check above enumerates from a DECLARATION: the service checks walk
    # SERVICES[] (the generated manifest), and the timer checks walk
    # `list-unit-files --type=timer` and then `continue` on any timer that is
    # not `is-enabled`. That skip is right for a timer somebody parked on
    # purpose — and it is indistinguishable from a timer that stopped being
    # enabled BECAUSE its service kept failing, or one that is `static`,
    # `indirect`, `generated` or `transient`, for all of which `is-enabled`
    # also exits non-zero. In every one of those cases the unit's failure is
    # dropped silently, and the watchdog reports a healthy box.
    #
    # Measured live 2026-08-31 on i-09b539c844515d549: `systemctl --failed`
    # listed llm-capability-probe.service (`status=2/INVALIDARGUMENT`,
    # `Start request repeated too quickly`, cause `cannot import name 'routes'
    # from 'nousergon_lib.egress'`). box-health last paged it 2026-08-25 and
    # has said nothing since, while the unit stayed failed throughout.
    #
    # WHY THIS IS SOURCE-INDEPENDENT, and why that is the whole point. It reads
    # systemd's OWN failed set rather than any list this repo maintains, so it
    # closes the class rather than the instance: it does not matter WHICH
    # enumeration dropped the unit, or whether the next gap is a template
    # instance, an unmanifested service or a timer somebody disabled. Anything
    # systemd calls failed that nothing else here named gets named. That also
    # makes it self-retiring in the right direction — fix a coverage gap
    # upstream and the unit stops appearing here, because it is covered.
    #
    # NOT hygiene, and not `watchdog:`. Every other coverage statement in this
    # file is about the watchdog's own bookkeeping and is recorded rather than
    # paged (overseer-policy.md section 3, invariant 17). This one names a unit
    # that IS down. The coverage gap is why nobody was told; the finding is the
    # outage.
    local failed_units failed_rc fu fu_result fu_status fu_journal fu_driver fu_exit
    failed_units=$(systemctl list-units --type=service --state=failed --no-legend --plain 2>/dev/null)
    failed_rc=$?
    if [ "$failed_rc" -ne 0 ]; then
        # Fail LOUD. An enumeration that cannot run is a watchdog malfunction,
        # never an empty failed set — the same rule the timer enumeration above
        # already follows, and the reason neither returns quietly.
        echo "watchdog: cannot enumerate failed units (systemctl list-units exited $failed_rc) — the failed-unit backstop did not run"
    else
        while IFS= read -r fu; do
            fu="${fu%% *}"
            [ -n "$fu" ] || continue
            [ "$(unit_is_covered "$fu" "${SERVICES[*]} ${RELEASE_CAPPED[*]}" "$covered_timer_svcs")" = "no" ] || continue
            fu_result=$(systemctl show "$fu" -p Result --value 2>/dev/null)
            # A skipped ExecCondition is not a failure (alpha-engine-config-I14071).
            [ "$fu_result" = "exec-condition" ] && continue
            fu_exit=$(systemctl show "$fu" -p InactiveExitTimestamp --value 2>/dev/null)
            # PIN, don't re-derive, for a poll of an already-classified run --
            # same reasoning and same helper as the timer-job-failing path
            # above (alpha-engine-config-I10723).
            fu_status=""; fu_journal=""
            fu_driver=$(timer_failure_pinned_driver "$fu" "${fu_result:-unknown}" "$fu_exit" "$(alerted_state_prior)")
            if [ -z "$fu_driver" ]; then
                fu_status=$(systemctl show "$fu" -p ExecMainStatus --value 2>/dev/null)
                if command -v journalctl >/dev/null 2>&1; then
                    _jargs=(-u "$fu" -n 40 --no-pager -o cat)
                    [ -n "$fu_exit" ] && _jargs+=(--since "$fu_exit")
                    fu_journal=$(journalctl "${_jargs[@]}" 2>/dev/null)
                fi
                fu_driver=$(timer_failure_driver "${fu_result:-unknown}" "$fu_status" "$fu_journal")
            fi
            # Same shape as `timer job failing:` on purpose — driver first, then
            # the failing run's own timestamp — so both route through the same
            # episode-keyed publish below and read identically in the channel.
            echo "unit failed and otherwise unmonitored: $fu (last run result=${fu_result:-unknown}, driver=${fu_driver}${fu_exit:+, failing run started ${fu_exit}})"
        done <<< "$failed_units"
    fi

    section_end failed_units "${sample_timings:-}"
    section_start memory_pressure_and_state
    # ── per-service cgroup memory pressure (alpha-engine-config-I4512) ─────
    # The 2026-07-27 failure: two services (litellm-proxy, llm-egress-proxy)
    # were pinned at their MemoryHigh ceiling with memory.pressure ~60% and
    # memory.events high in the thousands, yet nothing surfaced this until
    # they failed to restart. memory.pressure some avg10 > 10 means the
    # service is spending >10% of time stalled on reclaim — a sustained
    # throttle. memory.events high > 0 means the cgroup has hit its soft
    # limit since boot.
    local cg evt pressure stall high_count throttle_state_seen=0
    for s in "${SERVICES[@]}"; do
        stall=""
        # cgroup v2 uses literal unit names under system.slice/ — hyphens and
        # dots are NOT hex-escaped for service units (confirmed on the actual
        # box 2026-07-28).  Hex escaping (e.g. \x2d) is only for slice unit
        # names where the prefixed "system-" separator must be distinguishable
        # from a hyphen in the unit's own name.
        cg="/sys/fs/cgroup/system.slice/${s}/memory.pressure"
        if [ -r "$cg" ]; then
            # PSI fields are KEY=VALUE, not whitespace-separated columns:
            #
            #   some avg10=55.27 avg60=53.82 avg300=51.32 total=525043914
            #
            # so $2 is the string "avg10=55.27" and `$2+0` is 0 in awk, for
            # every value this check exists to catch. The predicate `val>10`
            # was therefore false unconditionally, from the day it shipped
            # (alpha-engine-config-I4512) until 2026-08-03 — a detector whose
            # parser made it structurally incapable of firing.
            #
            # Measured, not inferred: on 2026-08-03 vires.service sat at
            # `some avg10=55.27 / full avg300=49.93` for ~18 minutes, wedged
            # hard enough that no HTTP request completed, and this check
            # emitted nothing across four consecutive 10-minute ticks. Proven
            # against a real PSI fixture in
            # tests/test_box_health_memory_pressure_check.py, which fails
            # against the pre-fix expression.
            pressure=$(awk '/^some /{split($2,kv,"="); v=kv[2]+0; if (v>10) printf "%.2f", v}' "$cg" 2>/dev/null)
            # avg60, not the avg10 the critical check uses. The throttle gate
            # asks a different question — "did this burst cost the service
            # anything?" — over the window the burst was counted in (a 10-min
            # tick), so the shorter average would let a burst that has already
            # subsided read as harmless. Field 3, since PSI orders
            # `some avg10= avg60= avg300= total=`.
            stall=$(awk '/^some /{split($3,kv,"="); printf "%.2f", kv[2]+0}' "$cg" 2>/dev/null)
            if [ -n "$pressure" ]; then
                # The live percentage goes to the JOURNAL, never into the
                # problem line. snapshot_problems is sampled RETRY_ATTEMPTS
                # times and confirms only lines present in EVERY sample, and
                # a PSI average moves between samples — so embedding it made
                # this line unable to confirm even once the predicate worked.
                # Second independent reason the same check could never page;
                # same class as test_box_health_budget_wiring's static-string
                # rule, which only covered the `memory budget:` prefixes.
                printf 'box_health: %s memory pressure detail: some avg10=%s%%\n' \
                    "$s" "$pressure" >&2
                echo "memory pressure: $s is stalled on reclaim against its memory cap"
            fi
        fi
        evt="/sys/fs/cgroup/system.slice/${s}/memory.events"
        if [ -r "$evt" ]; then
            high_count=$(awk '/^high/{print $2}' "$evt" 2>/dev/null)
            # Baseline is read from the file written at the END of the previous
            # RUN, never updated mid-run. That is load-bearing: snapshot_problems
            # is sampled up to RETRY_ATTEMPTS times and only problems present in
            # EVERY sample are reported. A baseline refreshed per sample would
            # make samples 2..N see a delta of ~0, the intersection would drop
            # the line, and real throttling would be silently filtered out by
            # the very mechanism meant to suppress false positives.
            classify_throttle_delta "$s" "$high_count" \
                "$(throttle_baseline "$s")" "$CGROUP_HIGH_DELTA_MIN" "$stall"
            throttle_state_seen=1
        fi
    done
    # An unwritable state directory makes the throttle check permanently
    # silent, because "no baseline" is its HEALTHY case — absence of a signal
    # reading as health is the exact class this whole check exists to end.
    # Report it rather than inheriting the silence.
    #
    # This is not hypothetical: box-health.service runs as User=ec2-user, which
    # cannot mkdir under root-owned /var/lib, so the first shipped version wrote
    # no baseline at all and the check was dead on arrival (fixed by
    # StateDirectory= in the unit).
    if [ "$throttle_state_seen" -eq 1 ]; then
        if ! mkdir -p "$THROTTLE_STATE_DIR" 2>/dev/null || [ ! -w "$THROTTLE_STATE_DIR" ]; then
            echo "watchdog: throttle state dir not writable ($THROTTLE_STATE_DIR) — cgroup throttling is UNMONITORED"
        fi
    fi
    unset cg evt pressure stall high_count throttle_state_seen

    # Durable-state coverage (T1-4, config-I5250). Any on-disk database that
    # budget.yaml::state[] does not declare is NAMED here.
    #
    # The point is not that undeclared state is unbacked — it is that nobody
    # has DECIDED. T1-4 accepts "replicated" or "accepted-loss with a stated
    # RPO"; what it forbids is state whose disposition was never considered,
    # because on disk that is indistinguishable from state someone chose to
    # risk. Before the 2026-07-28 audit, every database on this box was in that
    # category, including the shared identity service's.
    #
    # Cheap by construction: pruned find over one tree, and skipped entirely
    # when the manifest is absent (that condition is already reported above).
    if [ "${MANIFEST_OK:-0}" -eq 1 ] && [ "${#STATE_DECLARED[@]}" -gt 0 ]; then
        # Initialised, not merely declared: `local x` leaves x UNSET, so the
        # first `${x}` append aborts the whole snapshot under `set -u`.
        local f d matched
        local undeclared_state=""
        while IFS= read -r f; do
            [ -n "$f" ] || continue
            matched=0
            for d in "${STATE_DECLARED[@]}"; do
                # Glob-aware: entries may be patterns, and a trailing / means
                # "anything under this directory".
                case "$f" in
                    $d|$d*) matched=1; break ;;
                esac
            done
            [ "$matched" -eq 1 ] || undeclared_state="${undeclared_state}${f} "
        done < <(find /home/ec2-user -maxdepth 4 -type f \
                     \( -name '*.db' -o -name '*.sqlite' \) \
                     -not -path '*/.cache/*' -not -path '*/node_modules/*' \
                     -not -path '*/.venv/*' -not -path '*/.git/*' 2>/dev/null)
        if [ -n "${undeclared_state:-}" ]; then
            echo "watchdog: undeclared durable state: ${undeclared_state%% } — add a state: row to budget.yaml (T1-4)"
        fi
    fi

    section_end memory_pressure_and_state "${sample_timings:-}"
    section_start ports_and_http
    # listening ports (mnemon/bun has no systemd unit here, so port is the probe).
    if [ -z "$SS_BIN" ]; then
        # Fail loud: a missing probe tool is a watchdog malfunction, NOT a port
        # outage. Reporting it distinctly stops a tooling/PATH regression from
        # masquerading as a fake all-ports-down alert (no-silent-fails). Persists
        # across samples, so it confirms and pages.
        echo "watchdog: ss probe unavailable (ss not found in /usr/sbin /sbin /usr/bin /bin)"
        section_end ports_and_http "${sample_timings:-}"
        return
    fi
    # Match ANY bind address: Streamlit binds 127.0.0.1:850x, but mnemon (bun)
    # binds *:8503, so an address-specific pattern false-alarms on 8503.
    local listening
    listening=$("$SS_BIN" -tln 2>/dev/null)
    if [ -z "$listening" ]; then
        # Empty output from a present binary = probe failure, not 5 dead ports.
        # A transient empty read drops out on the next sample; a persistent one
        # confirms and pages.
        echo "watchdog: ss probe returned no output (cannot verify ports)"
        section_end ports_and_http "${sample_timings:-}"
        return
    fi
    workload_port_problems "$listening"

    http_liveness_problems
    check_alert_drain_liveness
    check_morning_signal_sync_drift
    section_end ports_and_http "${sample_timings:-}"
    install_start_dependency_problems
}

log_run() {
    local rc="$1" detail="$2" timing timings="$SECTION_TIMINGS"
    local -a timer_words=()
    read -r -a timer_words <<< "$ENABLED_TIMER_UNITS"
    if [ -n "${sample_timings:-}" ]; then
        while IFS= read -r timing; do
            timings+="${timing} "
        done < "$sample_timings"
    fi
    # %q keeps diagnostic line breaks out of the journal. The observed
    # findings themselves are published to the console or alert channel.
    printf 'box_health: run_id=%s outcome=%s exit=%s services_checked=%s timers_checked=%s samples=%s%s timings_ms=%q sample_detail=%q\n' \
        "${INVOCATION_ID:-$(date +%s)-$$}" "$RUN_OUTCOME" "$rc" "${#SERVICES[@]}" \
        "${#timer_words[@]}" "$attempt" "$RUN_GAUGES" "${timings% }" "$detail" >&2
}

# Re-baseline the throttle counters on the way out — once per RUN, after every
# confirmation sample has read the OLD baseline. An EXIT trap rather than a
# call at the bottom because the all-healthy path `exit 0`s early; without the
# trap the baseline would only advance on runs that found a problem, so a
# healthy box would accumulate an ever-growing delta and eventually page for no
# reason.
RUN_OUTCOME=error
attempt=1
sample_diagnostics=""
sample_timings=""
record_run() {
    local rc=$? detail=""
    if [ -n "$sample_diagnostics" ]; then
        detail=$(head -c 1024 "$sample_diagnostics")
    fi
    log_run "$rc" "$detail"
    [ -z "$sample_diagnostics" ] || rm -f -- "$sample_diagnostics"
    [ -z "$sample_timings" ] || rm -f -- "$sample_timings"
    # An incomplete sample must leave the last observed counters available.
    if [ "$RUN_OUTCOME" != killed ]; then
        throttle_baseline_write
    fi
}

trap record_run EXIT
trap 'RUN_OUTCOME=killed; exit 143' TERM INT
sample_diagnostics=$(mktemp) || sample_diagnostics=""
# The snapshot runs in a command-substitution subshell. Keep each finished
# section in a file shared with the parent, even when the sample is killed.
sample_timings=$(mktemp) || sample_timings=""

# Gauges flow on every tick regardless of health outcome (see emit_metrics).
section_start emit_metrics
emit_metrics
section_end emit_metrics

# The live systemd start-dependency graph, read ONCE per run — before
# snapshot_problems, whose four confirmation samples then replay the same cached
# result (alpha-engine-config-I9062).
section_start install_start_dependency_scan
install_start_dependency_scan
section_end install_start_dependency_scan

# The enabled-timer list and the unmonitored-service list, read ONCE per run
# for the same reason (alpha-engine-config-I15519): see timer_enablement_scan.
section_start timer_enablement_scan
timer_enablement_scan
section_end timer_enablement_scan
section_start unmonitored_services_scan
UNMONITORED_SERVICES=$(unmonitored_enabled_services /etc/systemd/system "${SERVICES[*]} ${RELEASE_CAPPED[*]} ${MONITOR_EXCLUDE[*]:-}")
section_end unmonitored_services_scan

# ... and the count as a NUMBER, published HERE rather than beside the other
# problem-derived gauges further down, because the all-healthy path `exit 0`s
# long before those are reached. A gauge that only exists on unhealthy runs
# cannot be told from a dead emitter — which is precisely what this check is
# about, so it may not have that shape itself.
#
# Published ONLY when the graph was actually read. On a scan failure the series
# goes MISSING rather than reporting 0: `no data` is never rendered as green
# (principles.md §7), and the paired `watchdog: ` problem line says so in words
# on the same run. Swallowed failure mode: a transient CloudWatch/credential
# error on a metrics-only publish — recorded on the journal line below plus the
# missing-data breach if it persists, exactly as emit_metrics does.
# Journal-only since 2026-10-09 (journal_gauge, alpha-engine-config-I11792).
if [ "$INSTALL_START_DEP_MEASURED" -eq 1 ]; then
    journal_gauge timers_with_install_start_dependency \
        "$(printf '%s' "$INSTALL_START_DEP_FINDINGS" | grep -c 'timer start-dependency:' || true)"
fi

# Per-unit memory headroom onto the console surface (config-I5863).
#
# ONCE PER RUN, HERE, AND NOT INSIDE snapshot_problems. snapshot_problems is
# sampled up to RETRY_ATTEMPTS times for confirmation; publishing from there
# would write the envelope four times per tick and, worse, would tie the console
# row to the confirmation intersection — so a condition that self-heals within
# the window would leave the console showing nothing at all, which is the state
# the surface exists to make impossible.
#
# BEFORE the EXIT trap re-baselines the throttle counters, so the delta this
# publishes is the same one classify_throttle_delta alerts on. Reversing these
# two lines makes every published delta zero, and a zero delta is exactly what a
# quiet box looks like.
#
# Unconditional on health, like emit_metrics above: a surface that publishes
# only when something is wrong cannot be distinguished from one that has died.
section_start headroom_publish
if [ -r "$BUDGET_CHECK" ]; then
    flock -s "$MEMORY_BUNDLE_ROOT/.lock" "$VENV_PY" "$BUDGET_CHECK" --emit-check --quiet >/dev/null 2>&1
    emit_check_rc=$?
    # 0, 1 and 2 are budget VERDICTS. They are already reported by the
    # --installed invocation inside snapshot_problems; treating them as failures
    # here would print an error line on every tick the box is merely tight. Only
    # rc=3 (the check could not run at all) is news, and only to the journal —
    # this is a rendering path, and a rendering failure must not manufacture a
    # box-health problem. The console shows a missing artifact as `unreadable`,
    # never `ok`, so the gap stays visible where it belongs.
    if [ "$emit_check_rc" -eq 3 ]; then
        echo "box_health: headroom console publish could not run (rc=3)" >&2
    fi
    unset emit_check_rc
fi
section_end headroom_publish

# Confirm-on-retry: keep only problems present in EVERY sample. The common
# all-healthy path takes a single sample and exits without added latency.
section_start sample_1
confirmed=$(snapshot_problems 2>"${sample_diagnostics:-/dev/null}")
section_end sample_1
if [ -z "$confirmed" ]; then
    publish_verdict 0
    publish_unalerted 0
    # ALERTED_NOW is empty here, so this clears EVERY standing page. That is
    # the clean-tick recovery path and the most common one there is
    # (alpha-engine-config-I8105).
    finalize_alert_lifecycle ""
    RUN_OUTCOME=ok
    exit 0
fi
while [ "$attempt" -lt "$RETRY_ATTEMPTS" ] && [ -n "$confirmed" ]; do
    sleep "$RETRY_DELAY"
    section_start "sample_$((attempt + 1))"
    next=$(snapshot_problems 2>"${sample_diagnostics:-/dev/null}")
    section_end "sample_$((attempt + 1))"
    # Intersection: problems present in BOTH the running set and this fresh
    # sample, matched on IDENTITY and carrying the fresher line — see
    # problem_identity for the mid-window flap that a byte-identical `comm -12`
    # turned into a spurious RESOLVED followed by a fresh CRITICAL.
    confirmed=$(confirm_intersect "$confirmed" "$next")
    attempt=$((attempt + 1))
done

# all flagged problems self-healed within the confirmation window → no page
if [ -z "$confirmed" ]; then
    publish_verdict 0
    publish_unalerted 0
    finalize_alert_lifecycle ""
    RUN_OUTCOME=ok
    exit 0
fi

# ── Severity split — THREE tiers ────────────────────────────────────────
#
# Severity is a property of the invariant breached, not of the check that
# emitted it — overseer-policy.md invariant 17.
#
# HISTORY, because both previous shapes were wrong in opposite directions.
# Before 2026-07-29 every problem published at `warning`, which krepis.alerts
# delivers silently: a service being DOWN was as quiet as a censored memory
# reading. That was fixed by splitting off `notice: ` lines at `info` and
# publishing EVERYTHING ELSE at `error`, which pushes. That fixed direction one
# and re-broke direction two — the box now pages for conditions where nothing is
# degraded. Measured over 2026-07-27..08-03: box-health accounted for 96 of ~138
# fleet alert publishes, ~70%, essentially all of it pushing, and the largest
# single contributor was `memory budget: BREACH` firing while the box sat at 39%
# of RAM against a 60% limit with 2.3 GB free.
#
# Two tiers cannot express that, because "the box is unhealthy" and "a declared
# invariant about the box has drifted" are different invariants:
#
#   critical  A product or the box is degraded RIGHT NOW, or a service cannot
#             come back if it restarts. PUSHES a phone notification.
#   warning   A declared invariant is breached, or our ability to observe one is
#             impaired, while nothing is currently degraded. CONSOLE ONLY since
#             alpha-engine-config-I9044 — it reaches the Overseer intake bus
#             through the drain, which is alive on the freshness-monitor's
#             event-time leg, and it reaches a human through the console's
#             fleet-check row rather than through a message in the chat. This
#             tier is DELEGATED, not discarded, and the channel is still its
#             fallback when the console cannot be written.
#   info      Hygiene about the monitoring itself. Console only.
#
# WHY THE DEFAULT IS `critical` AND NOT `warning`. classify_problem_severity
# below is an allow-list of things permitted to be quiet. A problem line that
# matches nothing falls through to critical and pages. That direction is
# deliberate: a new check added without a tiering decision must fail loud, never
# inherit silence. test_box_health_severity_tiers.py asserts the classification
# is TOTAL over every problem string this file emits, so the fall-through is a
# backstop against a check added in a hurry, not the normal path.
#
# WHAT THIS DEPENDS ON, stated because it is the risk the change creates: the
# `warning` tier reaches the plane through the drain and reaches a human through
# the console. A drain outage therefore converts this tier from "delegated" to
# "console-only", which is why the console row publishes on EVERY run and
# renders a missing artifact as `unreadable` rather than `ok` — an unobserved
# surface must not read healthy. That coupling is real and is why box-health's
# own `watchdog:` coverage lines stay in this tier rather than dropping to info.
classify_problem_severity() {
    case "$1" in
        # ── info: hygiene about the MONITORING, substantive check still runs ──
        "notice: "*) echo info ;;

        # ── warning: a declared invariant drifted; nothing is degraded now ────
        # T1-8 IS CONSOLE-ONLY (alpha-engine-config-I7858, Brian ruling
        # 2026-08-21: "if i'm 4x away from the wall then i certainly no longer
        # want to be alerted of it").
        #
        # THE TIER WAS TRACKING THE WRONG INVARIANT. shared-application-host-
        # policy draws a distinction this classifier never did: T1-8
        # (sum(anon+swap) <= 50% of RAM) is a §5 HEADROOM invariant whose remedy
        # is "lower a cap, free memory, or move a service"; E3 (sustained
        # MemAvailable < 250 MB) is the §6 EXIT TRIGGER whose remedy is a resize
        # or a split. The policy says in as many words that the two "can
        # disagree in both directions and routinely will". This line put the
        # first one on the same channel as the second.
        #
        # Measured 2026-08-21 while the breach stood: MemAvailable 1128 MB
        # against E3's 250 MB threshold -- 4.5x away -- with zero kernel OOM
        # kills and `memory.pressure full avg300=0.00`. The finding was true,
        # standing, already ruled on (alpha-engine-config-I7804), and arrived in
        # the channel for 90 of 274 watchdog runs over fourteen days. That is
        # the single largest source of box-health traffic Brian sees.
        #
        # `info`, NOT deleted, and the difference is the whole design: the info
        # tier does not publish to krepis.alerts, but emit_hygiene_envelope
        # renders it on the console on EVERY run including clean ones, with the
        # finding's age. principles.md §7 -- a component emitting nothing is
        # unobserved, not healthy -- so the breach stays continuously visible
        # where a standing condition belongs, and stops arriving where a
        # changing one does.
        #
        # WHAT STAYS LOUD, deliberately, because this is the line someone will
        # later read as "memory alerts were turned off":
        #   "low memory: "*        -> critical (that IS E3's condition)
        #   "memory pressure: "*   -> critical (stalled on reclaim)
        #   OOMKills               -> its own CloudWatch alarm, untouched
        #   mem-available-crit/warn -> their own CloudWatch alarms, untouched
        # Nothing that indicates the box is actually running out of memory was
        # moved. What moved is the declared bound about how much headroom we
        # said we wanted.
        "memory budget: BREACH"*) echo info ;;
        "cgroup throttle: "*) echo warning ;;
        "disk high: "*) echo warning ;;
        "timer has not run in "*) echo warning ;;
        "timer enabled but not active"*) echo warning ;;
        "timer will never fire again: "*) echo warning ;;
        "service running but NOT enabled: "*) echo warning ;;
        # Coverage blindness. Serious — detection blindness outranks the defects
        # it hides — but it is a statement about the WATCHDOG, and
        # overseer-policy.md section 3 is explicit that the watchdog's findings
        # about its own coverage are "recorded and swept, never paged".
        "watchdog: "*) echo warning ;;
        # alpha-engine-config-I8990: a morning-signal run on stale code is a
        # real, standing finding — not hygiene about the monitor itself — but
        # NOT "degraded right now" in the critical sense either: the unit's
        # own `ExecStartPre=-` is a deliberate, already-ruled-on decision that
        # a transient sync blip must never SKIP an episode, so a stale run is
        # an accepted, bounded risk of that choice, not an outage. It is
        # exactly the shape `warning` exists for — a declared invariant
        # (running code == origin/main) has drifted while nothing about the
        # box or the episode's delivery is down — so it stays visible on the
        # console with its age (never silently discarded) without paging.
        # Whether a stale morning-signal run should instead PAGE is Brian's
        # call, same as removing the `-` itself (issue's option (b)); this
        # tier can be revisited if he rules it should.
        "morning-signal stale: "*) echo warning ;;

        # ── critical: degraded now, or cannot recover ─────────────────────────
        # Everything below is listed rather than left to the default so the
        # intent is on the record and the totality test can see it.
        "service down: "*) echo critical ;;
        "paused workload "*) echo critical ;;
        "retired workload "*) echo critical ;;
        "workload pause policy "*) echo critical ;;
        "service not answering HTTP"*) echo critical ;;
        # alpha-engine-config-I10228: a declared health route answering
        # non-200 is the same class of finding as not answering at all — the
        # route exists to say more than "something is listening", so a
        # service failing its OWN declared check pages exactly as a wedge
        # does.
        "declared health route did not answer 200: "*) echo critical ;;
        "port not listening: "*) echo critical ;;
        "low memory: "*) echo critical ;;
        "disk critical: "*) echo critical ;;
        "memory pressure: "*) echo critical ;;
        "timer job failing: "*) echo critical ;;
        # The failed-unit backstop. `critical` because the line names a unit
        # systemd itself reports FAILED — it is an outage, not a statement
        # about the watchdog's bookkeeping, which is the distinction that
        # keeps every other coverage finding in the `watchdog: ` -> warning
        # row above (overseer-policy.md section 3, invariant 17). It is
        # published through the same episode-keyed path as `timer job
        # failing:` so a standing failed unit pages once per episode, not
        # once per dedup window.
        "unit failed and otherwise unmonitored: "*) echo critical ;;
        # Latent, not current — but the unit cannot start again, and
        # reboot-if-needed.timer makes that an unattended, all-at-once event.
        "unit cannot restart: "*) echo critical ;;
        # alpha-engine-config-I7858: this check's whole purpose is to be an
        # independent backstop on the Overseer alert-drain — it must page,
        # not join a tier whose delivery depends on the same drain.
        "alert-drain not consuming: "*) echo critical ;;

        *) echo critical ;;
    esac
}

criticals=""; warnings=""; notices=""
while IFS= read -r _line; do
    [ -z "$_line" ] && continue
    case "$(classify_problem_severity "$_line")" in
        info)     notices="${notices}${_line}"$'\n' ;;
        warning)  warnings="${warnings}${_line}"$'\n' ;;
        *)        criticals="${criticals}${_line}"$'\n' ;;
    esac
done <<< "$confirmed"

# Strip the trailing newline each accumulator carries. NOT cosmetic: publish_problems
# does `mapfile -t _problems <<< "$lines"`, and `<<<` appends its own newline, so a
# value ending in "\n" yields a final EMPTY element — which renders as a bare " - "
# bullet in the message and, worse, lands in the dedup key. The previous shape got
# this for free because `$( ... )` strips trailing newlines; building the strings in
# the shell does not, and the difference is invisible until an alert fires.
criticals="${criticals%$'\n'}"
warnings="${warnings%$'\n'}"
notices="${notices%$'\n'}"

# The verdict metric counts problems that mean the BOX IS UNHEALTHY — the
# critical tier only. A warning is a statement about a declared bound, not
# evidence the box is degraded, and folding it in here is what made the gauge
# track bookkeeping. Neither lower tier is dropped from view: each has its own
# delivery below, and every tier reaches the Overseer bus via krepis.alerts.
publish_verdict "$(printf '%s' "$criticals" | grep -c . || true)"
while IFS= read -r problem; do
    if [ -n "$problem" ]; then
        printf 'box_health: finding=%s\n' "$problem" >&2
    fi
done <<< "$criticals"$'\n'"$warnings"

# Coverage as a NUMBER, not N lines of prose (config#6657 deliverable 3): how
# many installed timers currently lack a `timers:` dead-man row. The per-timer
# `notice:` lines still name each one; this makes the gap a plottable series
# whose zero is emitted too — a timer added to the box without a row moves a
# graph instead of only appending prose nobody reads. Swallowed failure mode:
# same as the other metric publishes — journal line plus the alarm's
# missing-data breach if it persists.
# Journal-only since 2026-10-09 (journal_gauge, alpha-engine-config-I11792).
journal_gauge timers_without_deadman \
    "$(printf '%s' "$notices" | grep -c 'timer has no dead-man threshold' || true)"

# problem_set_dedup_key SEVERITY JOINED_LINES — the set-derived identity key.
#
# Split out of publish_problems, unchanged, so publish_per_condition below
# derives each condition's key by the SAME rule. A single-condition page
# therefore keeps the byte-identical key it has always had, and its prior
# state row, dedup marker and later clear all still pair across a deploy.
problem_set_dedup_key() {
    printf 'boxhealth-%s-%s' "$1" "$(printf '%s' "$2" | tr ' /' '__' | cut -c1-64)"
}

# publish_per_condition SEVERITY DEDUP_MIN PREFIX LINES — one page per
# CONDITION, not one page per SET (alpha-engine-config-I14071).
#
# THE DEFECT. The general critical tier published every confirmed line in ONE
# page whose identity key was derived from the whole set. So the identity of a
# standing condition depended on which OTHER conditions happened to be true:
# when the console stopped answering HTTP while the root disk was already
# >=90%, the disk page "ended" (a log-only clear for a condition still live)
# and a NEW page "opened" for disk + HTTP; when the console recovered, that
# page "ended" and disk "opened" yet again. Every change in an unrelated
# condition re-announced the standing one to the channel.
#
# Measured from the alert log (ops/alerts/v1), 2026-11-24..30, box-health:
# 44 channel records carried a multi-condition key (30 disk + console HTTP,
# 14 disk + console memory stall). Example, 2026-11-28: the disk + memory-stall
# page opened 10:23; at 12:23:30 the stall ended and in the same run the disk
# line was paged to the channel AGAIN as `opened` while the combined page was
# cleared. The disk condition never ended; its identity did.
#
# THE FIX. Each line gets its own key, derived by problem_set_dedup_key from
# that line alone — the key a single-condition page already had. Lines whose
# 64-character key prefix coincides share ONE page (as they always did), so
# two findings can never collide into a self-suppressing dedup marker.
#
# NOT A LOOSENING. Every confirmed critical line is still published, at the
# same severity and window, through the same publish_problems path; nothing is
# filtered. What changes is only that a condition keeps its identity while
# another comes and goes: it stays `still_open` instead of being cleared and
# re-opened, and the clear that eventually fires names the condition that
# actually ended.
publish_per_condition() {
    local severity="$1" dedup_min="$2" prefix="$3" lines="$4"
    [ -n "$lines" ] || return 0
    local line key keys="" grouped
    while IFS= read -r line; do
        [ -n "$line" ] || continue
        key=$(problem_set_dedup_key "$severity" "$line")
        keys="${keys}${key}"$'\t'"${line}"$'\n'
    done <<< "$lines"
    # First-seen order of the distinct keys, so the publish order follows the
    # (sorted) confirmed set and is stable run to run.
    while IFS= read -r key; do
        [ -n "$key" ] || continue
        grouped=$(printf '%s' "$keys" | awk -F'\t' -v k="$key" '$1 == k { print $2 }')
        # ONE SEND PER OPEN ALERT (alpha-engine-config-I14071, Brian's
        # 2026-11-06 ruling). The opening page went to the channel; a tick that
        # finds the SAME identity still standing is a repeat, and the hourly
        # dedup window used to re-send it to Telegram (58 `still_open` sends
        # in 2026-11-28..12-05, disk critical and console HTTP). It now goes to
        # the console envelope and the alert log only. Not a loosening: the
        # condition is still published at the same severity and window, the
        # alarm and the opening page are untouched, and a console render
        # failure falls back to the channel (console_route_fallback).
        # OPENING page too (alpha-engine-config-I14071, Brian 2026-12-07: "we
        # should not be receiving" these; every box-health finding's "You:" line
        # is "nothing", the evening sweep fixes it). console_page = console row
        # plus a bus/alert-log record with no Telegram message; the channel is
        # still the fallback if the console envelope cannot be written.
        local _dest=console_page
        [ "$(alerted_state_lifecycle "$key")" = "still_open" ] && _dest=console
        publish_problems "$severity" "$dedup_min" "$prefix" "$grouped" "$key" "$_dest"
    done < <(printf '%s' "$keys" | cut -f1 | awk '!seen[$0]++')
}

# publish_problems SEVERITY DEDUP_MIN PREFIX LINES [DKEY_OVERRIDE] [DESTINATION]
# One path for both tiers so they cannot drift apart in formatting, dedup
# behaviour, or failure reporting.
#
# DESTINATION defaults to `channel` and is the routing decision, not a mute
# switch. `console` means: derive the identity, record the condition in
# ALERTED_NOW exactly as a channel page does — so its later clear diffs
# identically and inherits this severity — and hand the publish to
# finalize_alert_lifecycle, which either renders it on the console or, if that
# fails, publishes it here after all through publish_page.
publish_problems() {
    local severity="$1" dedup_min="$2" prefix="$3" lines="$4" dkey_override="${5:-}" destination="${6:-channel}" send_key="${7:-}"
    [ -z "$lines" ] && return 0
    local msg dkey p
    mapfile -t _problems <<< "$lines"
    msg="dashboard EC2 (${INSTANCE_ID}) ${prefix}:"
    for p in "${_problems[@]}"; do msg="$msg"$'\n'" - $p"; done
    if [ -n "$dkey_override" ]; then
        # A caller with a stable, non-textual identity for this finding (the
        # timer-job-failing dedup, alpha-engine-config-I7677) -- used verbatim
        # rather than folded into the set-derived key below.
        dkey="$dkey_override"
    else
        # dedup key derived from the problem set, so the same ongoing issue
        # alerts once per window rather than every 10 min. Namespaced by
        # severity so a notice cannot suppress an alert that happens to share
        # its text.
        dkey=$(problem_set_dedup_key "$severity" "${_problems[*]}")
    fi
    if [ "$destination" = "console" ]; then
        DEFERRED_PAGE_SEV[${#DEFERRED_PAGE_SEV[@]}]="$severity"
        DEFERRED_PAGE_WIN[${#DEFERRED_PAGE_WIN[@]}]="$dedup_min"
        DEFERRED_PAGE_DKEY[${#DEFERRED_PAGE_DKEY[@]}]="$dkey"
        DEFERRED_PAGE_MSG[${#DEFERRED_PAGE_MSG[@]}]="$msg"
        DEFERRED_PAGE_COUNT[${#DEFERRED_PAGE_COUNT[@]}]="${#_problems[@]}"
    elif [ "$destination" = "console_page" ]; then
        CONSOLE_PAGE_SEV[${#CONSOLE_PAGE_SEV[@]}]="$severity"
        CONSOLE_PAGE_WIN[${#CONSOLE_PAGE_WIN[@]}]="$dedup_min"
        CONSOLE_PAGE_DKEY[${#CONSOLE_PAGE_DKEY[@]}]="$dkey"
        CONSOLE_PAGE_MSG[${#CONSOLE_PAGE_MSG[@]}]="$msg"
        CONSOLE_PAGE_COUNT[${#CONSOLE_PAGE_COUNT[@]}]="${#_problems[@]}"
        CONSOLE_PAGE_SENDKEY[${#CONSOLE_PAGE_SENDKEY[@]}]="$send_key"
        for p in "${_problems[@]}"; do
            [ -n "$p" ] || continue
            CONSOLE_ROUTED_LINES="${CONSOLE_ROUTED_LINES}${p}"$'\n'
        done
    else
        publish_page "$severity" "$dedup_min" "$dkey" "$msg" "${#_problems[@]}" "$send_key" || true
    fi
    # Recorded whatever the publish outcome was: this file remembers which
    # CONDITIONS are standing, not which messages were delivered. Recording
    # only on success would mean a condition whose page failed could never
    # emit a clear either — one dropped signal turned into two. Delivery
    # failure has its own series (health_problems_unalerted).
    for p in "${_problems[@]}"; do
        [ -n "$p" ] || continue
        ALERTED_NOW="${ALERTED_NOW}${dkey}"$'\t'"${severity}"$'\t'"${p}"$'\n'
    done
}

# timer-job-failing findings get their OWN identity-keyed publish, one per
# unit, instead of sharing the general critical tier's set-derived
# text+cooldown dedup (alpha-engine-config-I7677 items 2-3). See
# timer_failure_dedup_key's docstring for why: a Result LEVEL that stays
# `exit-code` for a whole weekly cadence must page once for that run, not once
# per cooldown window for up to 7 days. And see timer_failure_episode_key,
# which wraps it, for the other half: a timer whose cadence is SHORTER than the
# outage must page once for the OUTAGE, not once per run.
#
# The window (43200min = 30d) is a backstop against a stuck alerts store, not
# the actual dedup mechanism -- the key disappearing from the prior rows when
# the unit finally succeeds is what clears the page, so no window shorter than the longest
# timer cadence on this box (currently ~7d, see router-degraded-mode-drill,
# morning-signal-bakeoff, reboot-if-needed, box-hygiene, fstrim) could ever be
# both short enough to re-arm promptly and long enough not to re-page a stale
# already-fixed run in between.
#
# On-demand re-verification (item 3, DECIDED): re-running the failing unit by
# hand -- `systemctl start <unit>` -- is the repair/reverify path. Success
# makes the finding disappear, which drops its key from the prior rows and
# clears the page on the box's own next tick. A LATER failure, after that
# clear, opens a new episode and pages again; a failure of the SAME unhandled
# fault does not (timer_failure_episode_key), which is the whole point -- an
# hourly timer failing all night is one condition, not twenty-four. Chosen over degrading to `warning` once
# (age > 1 box-health cycle AND a newer deployed ExecStart target exists):
# that alternative needs a freshness comparison against the unit's ExecStart
# target through this box's multiple path-indirection layers (see the
# ALERT_PY two-candidate-path resolution near the top of this file for how
# fragile that kind of comparison already is here) for a benefit
# `systemctl start` already delivers directly and unambiguously.
timer_criticals=""; other_criticals=""
while IFS= read -r _line; do
    [ -z "$_line" ] && continue
    case "$_line" in
        # Both unit-level failure findings, both carrying (unit, Result,
        # InactiveExitTimestamp), so both take the identity-keyed publish
        # rather than the set-derived one. Adding the backstop here rather
        # than giving it a parallel mechanism is policy-shared-code's mirror
        # rule applied in-file: a second episode-keying implementation would be
        # a second thing to keep correct, and the two would drift the first
        # time only one of them was fixed.
        "timer job failing: "*) timer_criticals="${timer_criticals}${_line}"$'\n' ;;
        "unit failed and otherwise unmonitored: "*) timer_criticals="${timer_criticals}${_line}"$'\n' ;;
        *)                      other_criticals="${other_criticals}${_line}"$'\n' ;;
    esac
done <<< "$criticals"
timer_criticals="${timer_criticals%$'\n'}"
other_criticals="${other_criticals%$'\n'}"

while IFS= read -r _tf_line; do
    [ -z "$_tf_line" ] && continue
    # Two prefixes, two resolutions. A `timer job failing:` line names the
    # TIMER, whose triggered service has to be resolved through `-p Unit`; a
    # backstop line already names the SERVICE. Getting this wrong would not
    # fail loudly — `systemctl show <service> -p Unit` returns the service
    # itself — but it would silently key the episode on the wrong Result, so
    # the two cases are separated explicitly rather than left to that
    # coincidence.
    _tf_svc=""
    case "$_tf_line" in
        "unit failed and otherwise unmonitored: "*)
            _tf_unit="${_tf_line#unit failed and otherwise unmonitored: }"
            _tf_unit="${_tf_unit%% (*}"
            _tf_svc="$_tf_unit"
            ;;
        *)
            _tf_unit="${_tf_line#timer job failing: }"
            _tf_unit="${_tf_unit%% (*}"
            [ -n "$_tf_unit" ] && _tf_svc=$(systemctl show "$_tf_unit" -p Unit --value 2>/dev/null)
            ;;
    esac
    # ── A RUN IN FLIGHT AT *PUBLISH* TIME (measured 2026-09-06) ────────────
    #
    # `Result` and `InactiveExitTimestamp` are read LIVE here, seconds to
    # minutes after the confirmation window that produced this line. If the
    # unit happens to be running at THIS instant, systemd has already reset
    # `Result` to `success` (the mechanism classify_timer_staleness documents
    # at length in its own in-flight branch), so the episode prefix becomes
    # `...-<unit>-success-`, no prior key can match it, and a standing episode
    # is republished under a brand-new key — the second way to open a spurious
    # episode for a condition that never ended.
    #
    # Same reasoning, same remedy: CARRY, do not re-derive. A run in flight is
    # not evidence about the finished run this line describes; the honest key
    # is the one the last actually-measured outcome was published under. If
    # there is no prior key — the episode genuinely opens while the unit is
    # mid-run — we fall through and derive one, which is the pre-existing
    # behaviour and the only option available.
    _tf_result=""; _tf_ts=""; _tf_key=""
    _tf_active=""
    if [ -n "$_tf_svc" ]; then
        _tf_active=$(systemctl show "$_tf_svc" -p ActiveState --value 2>/dev/null)
    fi
    case "$_tf_active" in
        activating|active|reloading|deactivating)
            _tf_key=$(alerted_timer_key "$_tf_unit") ;;
    esac
    # The EPISODE key, not the run key — see timer_failure_episode_key for the
    # five-CRITICAL/five-RESOLVED hour-by-hour flap that made this necessary.
    # ALERTED_NOW is appended to by publish_problems as we go, but the prior
    # rows are fixed for the whole run (the state file is not rewritten until
    # alerted_state_write on the way out), so every unit in this loop sees the
    # same prior set.
    #
    # DRIVER, Result and the failing run's timestamp all come off the line
    # itself (timer_failure_line_driver / _line_result / _line_started), never
    # a fresh systemctl/journalctl read — the run this line describes can have
    # finished or advanced by the time this loop reaches it, seconds to
    # minutes later, and a live read then describes a DIFFERENT run than the
    # line's own prose (alpha-engine-config-I10237, I10613).
    _tf_driver=$(timer_failure_line_driver "$_tf_line")
    if [ -z "$_tf_key" ]; then
        _tf_result=$(timer_failure_line_result "$_tf_line")
        _tf_ts=$(timer_failure_line_started "$_tf_line")
    fi
    # A line whose parsed Result is `success`, or that failed to parse at all,
    # describes a run that is no longer failing (or was never one this
    # function generated) — never publish it. Measured 2026-09-13: exactly
    # this shape produced a "timer job failing" CRITICAL keyed on
    # Result=success for a 3-minute credential blip that had already cleared.
    if [ -z "$_tf_key" ]; then
        case "$_tf_result" in
            ""|success)
                echo "box_health: dropping stale timer-failure line for ${_tf_unit:-unknown} — parsed result='${_tf_result:-<unparseable>}', not the failure it once was: $_tf_line" >&2
                continue
                ;;
        esac
    fi
    [ -n "$_tf_key" ] || _tf_key=$(timer_failure_episode_key \
        "$_tf_unit" "$_tf_result" "$_tf_driver" "$_tf_ts" "$(alerted_state_prior | cut -f1)")
    # console_page, not channel (alpha-engine-config-I14071, Brian 2026-12-03):
    # a failing timer or unit is fixed by the evening sweep, so its "You:" line
    # is "nothing" and it does not belong in the operator chat. It is still on
    # the console row, the alert bus and the alert log the sweep plans from, and
    # it goes to the channel if the console envelope cannot be written.
    publish_problems critical "$TIMER_FAILURE_SEND_WINDOW_MIN" "health alert" "$_tf_line" "$_tf_key" console_page \
        "$(timer_failure_send_key "$_tf_unit" "$(timer_failure_line_result "$_tf_line")" "$_tf_driver")"
done <<< "$timer_criticals"

criticals="$other_criticals"

# `critical`, not `error`. Both push identically today (krepis.alerts'
# SEVERITY_PUSH is {error, critical}), so this is not what makes the tier loud —
# the tier is loud because it is the only one left in that set. It is spelled
# `critical` so the rendered `[CRITICAL]` tag matches what the tier now means,
# and so a future narrowing of SEVERITY_PUSH to `critical` alone does not
# silently disarm this line.
#
# PER CONDITION, not per set (alpha-engine-config-I14071): see
# publish_per_condition. The warning tier below is unchanged and keeps its
# set-derived key; it routes to the console, not the channel.
publish_per_condition critical 60 "health alert" "$criticals"
# Silent in-channel, and deliberately so. Still SNS, still on the Overseer intake
# bus as alert class `box-health` (intake: bus, response: drain-queue).
#
# DAILY, NOT HOURLY (alpha-engine-config-I7822). This window was 60 minutes,
# matching critical, on the reasoning that "the tier changes who is woken, never
# how often the finding is recorded". Measured 2026-08-20: the standing
# `memory budget: BREACH` produced 24 notifications in 24 hours for one
# unchanged condition with an open decision on it (#7804), and Brian asked why
# he was still being dinged. A finding this tier itself labels "(no action
# urgent)" has no reader at an hourly cadence -- re-notification is only
# informative if something CHANGED.
#
# This suppresses repetition, never a new finding, and the mechanism is the
# dedup KEY rather than the window: `publish_problems` derives it from the
# problem SET, so a warning appearing, clearing, or changing text yields a
# different key and pages immediately regardless of this number. What the
# window governs is exactly one thing -- how often an UNCHANGED set is
# repeated. 1440 matches the `info` tier below, which already carries the
# identical "(no action urgent)" label and was already daily; the two tiers
# making the same promise at different cadences was the inconsistency.
#
# Criticals stay at 60. A degraded-now condition is worth repeating hourly
# precisely because it is not standing.
# 43200min = 30 days, reusing the backstop interval the timer-job-failing
# publish above already uses. Was 1440 (alpha-engine-config-I7822), which was
# itself down from 60.
#
# WHY DAILY WAS STILL WRONG. The tier is "silent", but silent here means
# krepis.alerts passing disable_notification=True, which suppresses the phone
# push and NOT the message — so a daily unchanged warning is a daily VISIBLE
# message about a condition that has a ruling on it (#7804). Measured
# 2026-08-20: the box oscillates tick-to-tick between rc=1 (T1-8 working-set
# breach, this tier) and rc=2 (hygiene, the tier below), so this fires most
# days for one already-decided fact.
#
# NOT SUPPRESSION, and the mechanism is the KEY not the window: publish_problems
# derives the dedup key from the problem SET, so a warning appearing, clearing
# or changing its text yields a different key and pages immediately whatever
# this number is. The window governs exactly one thing — how often an UNCHANGED
# set repeats. The console row (emit_hygiene_envelope below) is what makes that
# safe: the standing set is visible there continuously with each finding's age,
# rather than having to be remembered between repeats.
#
# AND IT IS NOW OFF THE CHANNEL TOO — the stated blocker was re-measured and is
# gone (alpha-engine-config-I9044).
#
# WAS: "all four alpha-engine-alert-drain-{0400,1000,1600,2200}utc schedules are
# DISABLED under the 2026-08-07 automation pause (alpha-engine-config-I6984), so
# the delegated consumer is not running on a schedule; removing this tier from
# the channel would leave it with no reader at all."
#
# NOW: those four schedules are still DISABLED — and the drain has run daily
# anyway, because it is dispatched by an EVENT-TIME leg rather than by them.
# EventBridge rule `alpha-engine-freshness-monitor-cron` (cron(0 12 * * ? *),
# ENABLED) fires the `alpha-engine-freshness-monitor` Lambda, which invokes
# `alpha-engine-overseer-dispatcher` with {"playbook":"alert-drain"} on a
# freshness CRITICAL (alpha-engine-config-I3282; FRESHNESS_MONITOR_DRAIN_
# DISPATCH_ENABLED=true, verified live; wired at nousergon-data/infrastructure/
# overseer/playbooks.yaml:192-231). Re-measured 2026-08-28 against the live
# account: drain_ledger objects under s3://alpha-engine-research/overseer/
# drain_ledger/ for 2026-08-24T1201Z, 08-25T1201Z, 08-26T1201Z, 08-26T1430Z,
# 08-27T1202Z and 08-28T1202Z, each with an EC2 spot run log. The delegated
# consumer is ALIVE, on a different trigger than the one that was measured.
#
# So the tier keeps its dedup window and its identity — the fallback still needs
# both — and the `console` destination hands the publish to
# finalize_alert_lifecycle. If the console envelope cannot be written, this
# exact page goes to the channel after all, through publish_page.
publish_problems warning  43200 "budget/coverage finding (no action urgent)" "$warnings" "" console

# LAST publish_problems above, so ALERTED_NOW is final here: every page this
# run carried is recorded, and every key that was carried last run and is not
# carried now gets its terminator. Before publish_unalerted below only because
# a failed clear is its own series, not a failed critical.
ALERTED_NOW="${ALERTED_NOW%$'\n'}"

# Neither lower tier publishes to krepis.alerts. Both go to the console, and so
# does every clear whose opening page did not buzz.
#
# WHY, and why the two previous fixes did not work. The whole three-tier design
# rested on `info` being invisible to the operator. It is not.
# krepis/alerts.py sets SEVERITY_PUSH = {error, critical} and passes
# disable_notification=True for everything else -- and Telegram's
# disable_notification suppresses the PHONE PUSH, not the message. The message
# still lands in the chat, and SNS delivery is identical at every severity. So
# there was never a tier that kept a finding out of Brian's channel, only one
# that arrived without a buzz.
#
# That is why this has been "fixed" twice without the alerts stopping:
# 2026-07-29 split the tiers, 2026-08-20 (#7822) lowered the warning window
# 60 -> 1440. Both tuned CADENCE and SEVERITY. Neither controls VISIBILITY,
# which was the actual complaint -- "why do I have to keep raising box health".
#
# Hygiene about the monitoring belongs on a board that shows how long it has
# been true, not in a stream that re-announces it (#7822 deliverable 3). See
# emit_box_health_hygiene.py for why this is routing and not suppression: the
# envelope publishes on EVERY run including clean ones, carries ran_at +
# cadence_minutes so the console marks it STALE if the emitter dies, and renders
# as `unreadable` -- never `ok` -- when the artifact is missing.
# Both lower tiers, one surface — and since alpha-engine-config-I9044 it is the
# only surface either uses, with the channel as their fallback rather than their
# default. finalize_alert_lifecycle renders these lines together with the run's
# console-routed clears, and publishes every one of them to the channel instead
# if the envelope cannot be written.
finalize_alert_lifecycle "$(printf '%s\n%s' "$notices" "$warnings" | grep -v '^$' || true)"

# LAST, deliberately: every critical publish above has now either landed or
# failed, so this is the only point at which UNALERTED_CRITICALS is final.
# Publishing it earlier would emit a count of failures that had not been
# attempted yet, which is the shape publish_verdict has and the reason this is
# a separate series rather than a second argument to it.
publish_unalerted "$UNALERTED_CRITICALS"
RUN_OUTCOME=attention
