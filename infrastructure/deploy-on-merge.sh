#!/bin/bash
# deploy-on-merge.sh — Refresh library dependencies,
# restart the public live and modern dashboard services, and verify health.
# Invoked via SSM (as root)
# from the dashboard deploy workflow AFTER the caller has already
# pulled the repo to the target SHA.
#
# The SSM command body owns the git pull (it must run before this
# script exists at the new path); this script owns everything after:
# pip / lib refresh, systemctl restarts, and the service-specific health
# gates for the public live site and the modern dashboards.
# The shared host nginx configuration is installed by the box-config deploy.
#
# Boot-pull.sh remains the daily safety-net for ALL repos. This is the
# dashboard-specific fast-path so a PR merge becomes live in ~30s
# instead of waiting for the next 12:00-UTC boot-pull cycle.
#
# Usage (typically via SSM, not direct):
#   bash infrastructure/deploy-on-merge.sh <target-sha>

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

# Same two-candidate resolution as ALERT_PY above.
for _gsl in "$(dirname "${BASH_SOURCE[0]}")/lib/git-sync-lock.sh" \
            /home/ec2-user/alpha-engine-dashboard/infrastructure/lib/git-sync-lock.sh; do
    if [ -r "$_gsl" ]; then . "$_gsl"; break; fi
done
unset _gsl

REPO_DIR="/home/ec2-user/alpha-engine-dashboard"
LOG="/var/log/dashboard-deploy.log"
TARGET_SHA="${1:-HEAD}"

# The public Streamlit /_stcore/health endpoint lives on 8502.
# Ports sourced from the systemd unit files in this repo. The live app
# sets baseUrlPath = "live" (live/.streamlit/config.toml, 2026-06-12 site
# cutover), which moves ALL its routes — including health — under /live.
LIVE_URL="http://localhost:8502/live/_stcore/health"
DASH_API_URL="http://localhost:8506/api/health"
DASH_WEB_URL="http://localhost:3002/dash"

log() { echo "$(date '+%Y-%m-%d %H:%M:%S') $*" | tee -a "$LOG"; }
# Most steps write their own detail only to $LOG on the box, so a refused
# deploy used to show nothing but "FAIL <step>" in the GitHub log (dashboard
# deploys were red 2026-11-23 to 12-02 with the reason visible only on the box,
# alpha-engine-config-I15077). On failure, echo this run's checker refusals to
# stdout, which deploy.yml prints from the SSM output. Only the memory and
# admission checkers' own refusal lines: unit names and byte counts, never
# pip or git output.
LOG_START=$(stat -c %s "$LOG" 2>/dev/null || echo 0)
refusal_lines() {
    # The refusal prefixes first; then the failing step's last lines, because
    # a checker can refuse before it reaches a prefixed finding (2026-12-02:
    # only "REFUSING to install" showed). Lines that look like credentials are
    # dropped: this output lands in a public Actions log.
    tail -c +"$((LOG_START + 1))" "$LOG" 2>/dev/null \
        | grep -E '^(memory (admission|maintenance) refused: |REFUSING )' \
        | tail -n 40
    echo "── last lines of the failing step ──"
    tail -c +"$((LOG_START + 1))" "$LOG" 2>/dev/null \
        | grep -v '^[0-9-]* [0-9:]* ' \
        | grep -viE 'token|secret|passw|authorization|bearer|ghp_|ghs_|AKIA|ASIA|https?://[^ ]*@' \
        | tail -n 20
}
fail() {
    log "FAIL $*"
    local reasons
    reasons=$(refusal_lines || true)
    if [ -n "$reasons" ]; then
        echo "── refusal reasons (this run) ──"
        echo "$reasons"
    fi
    exit 1
}

# ── What this deploy cost, measured (alpha-engine-config-I7298) ─────────────
#
# The deploy is the largest single memory event on this box and it was the one
# thing outside the memory budget. deploy.yml delivers it over `ssm
# send-command`, so until now every byte the build touched was charged to
# `amazon-ssm-agent.service`'s cgroup: 1689 MB peak against 34 MB of the
# agent's own anon (measured 2026-08-14). The budget could read comfortably
# inside its 4372 MB bound while a multi-hundred-MB build ran beside it on a
# 3839 MB box, and nothing could tell the two apart because they shared a
# cgroup named after the wrong thing.
#
# deploy.yml now runs this script inside its own transient `systemd-run
# --scope`, so the accounting is separated. This reports what that scope
# actually used, every run, on the way out.
#
# NO CAP IS APPLIED YET, deliberately. The 1689 MB figure is an 18-day
# high-water mark over the agent's whole life including page cache — it is not
# a deploy measurement, and capping from it would be the estimate-instead-of-
# measurement mistake this file's neighbours keep recording. Three or more real
# readings from THIS metric are what a cap gets derived from (I7298 step 2).
#
# EXIT trap, not a line before `exit 0`: the revert path exits 1 from inside
# a function, and a failed deploy's footprint is the one we would most want.
report_deploy_footprint() {
    local rc=$?
    local cg peak_mb
    cg=$(awk -F: '{print $3}' /proc/self/cgroup 2>/dev/null | head -1)
    peak_mb=$(( $(cat "/sys/fs/cgroup${cg}/memory.peak" 2>/dev/null || echo 0) / 1048576 ))
    if [ "$peak_mb" -le 0 ]; then
        # Not a failure: this script is still runnable by hand outside a scope,
        # and a cgroup v1 or unreadable path is a missing reading, not a bad
        # deploy. Say so rather than publishing a zero, which would land on the
        # metric as "the deploy used nothing".
        log "deploy footprint: unavailable (cgroup ${cg:-unknown}) — not published"
        return $rc
    fi
    log "deploy footprint: peak ${peak_mb} MB in cgroup ${cg}"
    aws cloudwatch put-metric-data --namespace "AlphaEngine/Box" \
        --metric-data "MetricName=deploy_peak_mb,Dimensions=[{Name=InstanceId,Value=${INSTANCE_ID}}],Value=${peak_mb},Unit=Megabytes" \
        2>&1 | head -1 | sed 's/^/deploy footprint publish failed: /' >&2 || true
    return $rc
}
# IMDSv2, mirroring box_health.sh's derivation rather than inventing a second
# one — the two publish into the same namespace and dimension, and a metric
# whose InstanceId is derived two different ways splits into two series the
# first time either derivation degrades.
_imds_tok=$(curl -s --max-time 2 -X PUT "http://169.254.169.254/latest/api/token" -H "X-aws-ec2-metadata-token-ttl-seconds: 60" 2>/dev/null || true)
INSTANCE_ID=$(curl -s --max-time 2 -H "X-aws-ec2-metadata-token: ${_imds_tok}" http://169.254.169.254/latest/meta-data/instance-id 2>/dev/null || echo "dashboard-ec2")
trap report_deploy_footprint EXIT

# wait_for_health URL LABEL — poll a health endpoint for up to 30s. Defined
# early (moved up from §4) so the §0 Python-parity self-heal below can reuse
# it post-restart without duplicating the polling loop.
wait_for_health() {
    local url="$1"
    local label="$2"
    local n=0
    while [ $n -lt 30 ]; do
        if curl -fsS --max-time 2 "$url" >/dev/null 2>&1; then
            log "OK   $label — health passed at t=${n}s"
            return 0
        fi
        sleep 1
        n=$((n + 1))
    done
    log "FAIL $label — health check timed out after 30s"
    return 1
}

# paths_changed OLD_SHA NEW_SHA -- path [path...]
#
# Returns 0 (true) if `git diff OLD_SHA NEW_SHA -- paths...` shows any real
# change, and returns 1 (false) only when the diff genuinely has none.
#
# This deliberately does NOT use the `git diff ... | grep -q PATTERN`
# one-liner that every diff-gated block here used to use. That form is
# unsafe under `set -o pipefail` (which this script sets): GNU grep's `-q`
# exits as soon as it sees the first match, closing its end of the pipe.
# `git diff` writes its output to the pipe in ~4KB stdio-buffered chunks
# (confirmed via strace — NOT one write() per line, and NOT gated on the
# 64KB pipe capacity), so a diff spanning more than one chunk (e.g. the
# multi-path §2b-2e diffs, or any multi-file diff whose match falls in an
# early chunk) can have `git diff` still writing a *later* chunk after grep
# has already exited and closed the pipe. That write gets SIGPIPE, git diff
# exits 141, and under `pipefail` the whole pipeline reports 141 — even
# though grep DID find a real match. `if pipeline; then` then evaluates
# as false on a truthy diff. This was confirmed by direct reproduction:
# replaying the exact §2e box-health command 100x under `set -o pipefail`
# returned non-zero ~99/100 times despite the diff always containing real
# changes (config#2242).
#
# The fix: capture git diff's own output AND exit code first (no pipe to
# grep at all), so grep never has a chance to race git's writes. A git-diff
# failure (non-zero exit, e.g. bad revision/object-availability issue) is
# NOT silently treated as "no change" — it's logged loudly and treated as
# "assume changed", since re-running an idempotent installer unnecessarily
# is far cheaper than silently skipping a needed reinstall.
#
# NOTE (config#2338): paths_changed() itself is fine, but every call site
# below used to diff `${CURRENT_SHA}~1..${CURRENT_SHA}` — i.e. "what changed
# in THIS merge's single commit step". If a deploy never executes (SSM
# delivery failure, config#2227 signature — detected in deploy.yml but not
# healed), the *next* deploy's `~1..HEAD` window still only covers its own
# single step and permanently skips whatever the missed commit touched. The
# §3b-3d unit blocks below never had this problem because they don't diff
# commit ranges at all — they `cmp` the repo file directly against the live
# installed copy, so it doesn't matter how many deploys were missed; the gate
# just asks "does live state match repo state right now". file_state_stale()
# generalizes that same pattern for the requirements/nginx/installer gates
# that used to be commit-range-gated.
paths_changed() {
    local old_sha="$1" new_sha="$2"
    shift 2
    local diff_out
    local diff_rc
    diff_out=$(sudo -u ec2-user git diff "$old_sha" "$new_sha" -- "$@" 2>&1)
    diff_rc=$?
    if [ $diff_rc -ne 0 ]; then
        log "WARN git diff $old_sha $new_sha -- $* failed (exit $diff_rc) — assuming changed: $diff_out"
        return 0
    fi
    # Here-string, NOT `printf ... | grep -q`. The config#2242 fix moved `git
    # diff` out of the pipe but left printf IN one, and printf is subject to the
    # identical race it documents above: grep -q exits on the first match and
    # closes the pipe, a large diff_out still being written gets SIGPIPE, exits
    # 141, and pipefail reports the pipeline as failed on a genuinely-true diff.
    # The gate then reads "unchanged" on a real change and silently skips an
    # installer re-run — the original config#2242 consequence, at a lower rate.
    #
    # Measured: test_deploy_on_merge_paths_changed.sh runs a large multi-file
    # diff 25x and requires 25/25; it hit 24/25 in CI on 2026-07-28. That test
    # existed but had never run in CI until it was wired in this session, which
    # is why a partial fix looked complete for weeks.
    #
    # A here-string is fed from a temp file: no writer process to signal, and no
    # pipeline for pipefail to inspect.
    grep -q '^[+-]' <<< "$diff_out"
}

# file_state_stale DST SRC [SRC...]
#
# State-compare gate (config#2338): returns 0 (true — "stale, needs action")
# if DST is missing, or if DST's content doesn't match SRC (first arg after
# DST). Additional SRC args are only used for existence-checking (see
# any_src_missing below) — deploy-on-merge always compares content 1:1 for
# scripts/units, one file at a time, so callers loop over file pairs rather
# than passing multiple SRCs to a single call. Same `cmp -s` primitive the
# §3b-3d unit blocks already use, factored out so the requirements/nginx/
# installer gates below can use it too. This is self-healing by construction:
# it never looks at *how many* commits were skipped, only whether the box's
# current state matches the repo's current state.
file_state_stale() {
    local dst="$1" src="$2"
    [ ! -f "$dst" ] || ! cmp -s "$src" "$dst"
}

# any_file_state_stale SRC:DST [SRC:DST...]
#
# Returns 0 (true) if ANY of the given "src:dst" pairs is stale per
# file_state_stale. Used by the §2b-2e installer gates, which each manage
# several files (a script + N systemd units) — if any one of them drifts
# from the repo, the whole idempotent installer re-runs (matching what the
# installer itself does: it re-copies everything unconditionally once
# invoked).
any_file_state_stale() {
    local pair src dst
    for pair in "$@"; do
        src="${pair%%:*}"
        dst="${pair#*:}"
        if file_state_stale "$dst" "$src"; then
            return 0
        fi
    done
    return 1
}

# ── Last-known-good SHA, for the §4 auto-revert (T1-3, config-I5250 gap 3) ──
#
# Recorded BEFORE anything mutates the box, and read from a file rather than
# from git: by the time §4 runs, HEAD is the sha that just failed, so `HEAD~1`
# would be wrong whenever a deploy was skipped or a merge brought several
# commits. The stamp is only advanced after a deploy passes its health checks,
# so it always names a sha that was OBSERVED healthy on this box — not one that
# was merely merged.
LAST_GOOD_SHA_FILE="/var/lib/dashboard-deploy/last-good-sha"

log "=== deploy-on-merge started — target=$TARGET_SHA ==="

cd "$REPO_DIR" || fail "cd $REPO_DIR"
CURRENT_SHA=$(sudo -u ec2-user git rev-parse HEAD)
log "repo HEAD -> $CURRENT_SHA"
log "$(sudo -u ec2-user git log --oneline -1)"

# Publish admission tooling independently of application maintenance. Otherwise
# a drifted application cap prevents delivery of the checker needed to qualify
# its repair. This mode cannot restart units, change caps, or arm timers.
bash "$REPO_DIR/infrastructure/install-box-health.sh" --memory-bundle-only >>"$LOG" 2>&1 \
    || fail "memory checker bundle publication"

# Capture the maintenance boundary before Python-parity can stop any service.
# The same set is used for the later application restart and rollback. An
# inactive or differently capped unit would be an activation, not maintenance.
DEPLOY_APPLICATIONS=(nous-ergon-live.service crucible-dash-api.service)
if [ -d "$REPO_DIR/dash-web" ]; then
    DEPLOY_APPLICATIONS+=(crucible-dash-web.service)
fi
# The watchdog normally uses the dashboard venv. Fall back to a usable
# system interpreter when Python-parity is about to repair the app venv.
MEMORY_PY="$REPO_DIR/.venv/bin/python"
if ! "$MEMORY_PY" -c 'import yaml' >>"$LOG" 2>&1; then
    MEMORY_PY=python3
fi
# An active unit restarts as maintenance at its installed caps. Any other unit
# would be activated by the restart below, so it must pass the same live
# capacity admission the resource-limit installer runs (first activation).
gate_applications() {
    local unit active=() inactive=()
    for unit in "$@"; do
        if systemctl is-active --quiet "$unit"; then active+=("$unit"); else inactive+=("$unit"); fi
    done
    if [ ${#active[@]} -gt 0 ]; then
        "$MEMORY_PY" "$REPO_DIR/infrastructure/check_memory_budget.py" --maintain-active "${active[@]}" >>"$LOG" 2>&1 \
            || fail "dashboard application maintenance would activate an unadmitted workload"
    fi
    if [ ${#inactive[@]} -gt 0 ]; then
        log "first activation of ${inactive[*]}: running capacity admission"
        "$MEMORY_PY" "$REPO_DIR/infrastructure/check_memory_budget.py" --preflight >>"$LOG" 2>&1 \
            || fail "capacity admission refused first activation of ${inactive[*]}"
    fi
}
gate_applications "${DEPLOY_APPLICATIONS[@]}"

# ── 0. Python-version SSoT self-heal (config#2791) ──────────────────────────
# .python-version is the single declared Python version this repo builds
# against (CI's `test` job now reads the same file — mirrors the dash-web
# Node/.nvmrc parity guard, config#2711/PR#450). Unlike the Node guard (which
# only FAILS on mismatch), this is a self-heal: an interpreter drift on this
# box is fixable in-place (install the missing minor via dnf, rebuild the
# venv, swap it in atomically) rather than requiring a human to SSH in.
# Idempotent: no-ops once the box venv already matches the SSoT.
PYVER_SSOT_FILE="$REPO_DIR/.python-version"
if [ -f "$PYVER_SSOT_FILE" ] && [ -f "$REPO_DIR/.venv/bin/python" ]; then
    SSOT_PYVER="$(tr -d '[:space:]' < "$PYVER_SSOT_FILE")"
    SSOT_PYVER_MAJOR_MINOR="$(printf '%s' "$SSOT_PYVER" | grep -oE '^[0-9]+\.[0-9]+')"
    BOX_VENV_PYVER="$(sudo -u ec2-user "$REPO_DIR/.venv/bin/python" -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")' 2>/dev/null || true)"
    if [ -z "$SSOT_PYVER_MAJOR_MINOR" ]; then
        log "WARN Python-parity self-heal: could not parse major.minor from $PYVER_SSOT_FILE (got '$SSOT_PYVER') — skipping"
    elif [ -z "$BOX_VENV_PYVER" ]; then
        log "WARN Python-parity self-heal: could not determine box venv's Python version — skipping"
    elif [ "$BOX_VENV_PYVER" = "$SSOT_PYVER_MAJOR_MINOR" ] \
        && sudo -u ec2-user "$REPO_DIR/.venv/bin/python" -m pip --version >>"$LOG" 2>&1; then
        log "OK   Python-parity self-heal: box venv already on $BOX_VENV_PYVER, matches SSoT $SSOT_PYVER_MAJOR_MINOR, pip functional — no-op"
    else
        # Two distinct trigger conditions land here: (a) version drift, the
        # original §0 scope; (b) version MATCHES SSoT but the functionality
        # probe (`python -m pip --version`) failed — the class the 2026-07-18
        # incident (config#2955, crucible-dashboard#478/#479) exposed: a venv
        # can pass the version check while its console-script wrappers or
        # site-packages are otherwise broken, and the version-only guard
        # would no-op right past it. Both drive the SAME rebuild+rollback
        # path below — this is a new entry condition into a proven path, not
        # a new rebuild path (config#2835's atomic-build-at-final-path +
        # rollback-on-health-gate-failure semantics are untouched).
        if [ "$BOX_VENV_PYVER" = "$SSOT_PYVER_MAJOR_MINOR" ]; then
            log "Python-parity self-heal: box venv on $BOX_VENV_PYVER (matches SSoT) but functionality probe failed ('python -m pip --version') — venv unhealthy, rebuilding"
        else
            log "Python-parity self-heal: box venv is $BOX_VENV_PYVER, SSoT ($PYVER_SSOT_FILE) requires $SSOT_PYVER_MAJOR_MINOR — rebuilding venv"
        fi

        # 1. Install the target interpreter via dnf if not already present
        # (AL2023 amazonlinux repo carries pythonX.Y packages directly).
        PY_DNF_PKG="python${SSOT_PYVER_MAJOR_MINOR}"
        if ! command -v "/usr/bin/${PY_DNF_PKG}" >/dev/null 2>&1; then
            log "installing $PY_DNF_PKG via dnf"
            dnf install -y "${PY_DNF_PKG}" >>"$LOG" 2>&1 \
                || fail "dnf install $PY_DNF_PKG"
        fi
        NEW_PY_BIN="/usr/bin/${PY_DNF_PKG}"
        [ -x "$NEW_PY_BIN" ] || fail "Python-parity self-heal: $NEW_PY_BIN not found after dnf install"

        # 2. Stop the 4 Python-venv-backed services BEFORE touching .venv
        # (config#2835 postmortem: a venv's console-script shebangs are
        # ABSOLUTE paths baked in by `venv`/`pip install` at the path the
        # venv was BUILT at. The old flow built the venv at a staging path
        # then `mv`'d it into place — every shebang (streamlit, uvicorn,
        # pip, ...) kept pointing at the now-deleted staging path, so systemd
        # exec failed with a misleading ENOENT. The fix: build+install the
        # venv directly at its FINAL path ($REPO_DIR/.venv, never relocated
        # after install) so no shebang is ever wrong. That requires the venv
        # to not exist at the final path while we build, hence stopping
        # services first — this is now brief PLANNED downtime, not a live
        # swap out from under running processes.)
        systemctl stop nous-ergon-live crucible-dash-api 2>>"$LOG" \
            || fail "python-parity self-heal: stop services before venv rebuild"
        log "stopped nous-ergon-live and crucible-dash-api for venv rebuild"

        # 3. Preserve the old venv for rollback, then build+install the new
        # venv DIRECTLY at the final $REPO_DIR/.venv path (no relocation).
        OLD_VENV_BACKUP="$REPO_DIR/.venv-prev-$(date +%s)"
        mv "$REPO_DIR/.venv" "$OLD_VENV_BACKUP" || fail "python-parity self-heal: mv old .venv aside"

        # _rollback_venv: restore the preserved old venv and restart services
        # on it. Called on ANY failure from here on — a failed swap must
        # never leave the box crash-looping on a broken/partial venv
        # (config#2835 defect 2: the old flow's post-swap health-gate
        # failure called `fail` directly, WITHOUT restoring the preserved
        # old venv, leaving all 4 services crash-looping for ~25 minutes).
        _rollback_venv() {
            log "ROLLBACK python-parity self-heal: restoring $OLD_VENV_BACKUP -> $REPO_DIR/.venv"
            rm -rf "$REPO_DIR/.venv"
            if ! mv "$OLD_VENV_BACKUP" "$REPO_DIR/.venv"; then
                log "FAIL python-parity self-heal: rollback mv itself failed — box has NO venv at $REPO_DIR/.venv, manual intervention required NOW"
                return 1
            fi
            systemctl restart nous-ergon-live crucible-dash-api 2>>"$LOG" \
                && wait_for_health "$LIVE_URL" "nous-ergon-live [post-rollback]" \
                && wait_for_health "$DASH_API_URL" "crucible-dash-api [post-rollback]"
        }

        sudo -u ec2-user "$NEW_PY_BIN" -m venv "$REPO_DIR/.venv" >>"$LOG" 2>&1 \
            || { _rollback_venv; fail "python-parity self-heal: venv create at $REPO_DIR/.venv (rolled back to previous venv)"; }
        sudo -u ec2-user "$REPO_DIR/.venv/bin/python" -m pip install --upgrade pip >>"$LOG" 2>&1 \
            || { _rollback_venv; fail "python-parity self-heal: pip upgrade in new venv (rolled back to previous venv)"; }

        NEW_VENV_PIP_TMPDIR="$REPO_DIR/.pip-tmp-parity-heal"
        rm -rf "$NEW_VENV_PIP_TMPDIR"
        sudo -u ec2-user mkdir -p "$NEW_VENV_PIP_TMPDIR" \
            || { _rollback_venv; fail "python-parity self-heal: mkdir $NEW_VENV_PIP_TMPDIR (rolled back to previous venv)"; }
        sudo -u ec2-user env TMPDIR="$NEW_VENV_PIP_TMPDIR" \
            "$REPO_DIR/.venv/bin/python" -m pip install -r "$REPO_DIR/requirements.txt" >>"$LOG" 2>&1 \
            || { _rollback_venv; fail "python-parity self-heal: pip install into new venv (rolled back to previous venv)"; }
        rm -rf "$NEW_VENV_PIP_TMPDIR"
        log "built venv directly at final path $REPO_DIR/.venv on $SSOT_PYVER_MAJOR_MINOR — no relocation, shebangs are correct by construction (old venv preserved at $OLD_VENV_BACKUP for rollback)"

        # 4. Restart the two Python-venv-backed services. The web app
        # uses Node and stays up during this interpreter swap.
        systemctl restart nous-ergon-live 2>>"$LOG" || { _rollback_venv; fail "python-parity self-heal: restart nous-ergon-live (rolled back to previous venv)"; }
        systemctl restart crucible-dash-api 2>>"$LOG" || { _rollback_venv; fail "python-parity self-heal: restart crucible-dash-api (rolled back to previous venv)"; }
        log "restarted nous-ergon-live and crucible-dash-api on new venv"

        # 5. Reuse the script's existing health-gate (§4) immediately, so a
        # bad interpreter swap is caught and visible NOW rather than only at
        # the end of the script after other work has also run. On failure,
        # AUTO-ROLLBACK (defect 2) instead of leaving the broken venv live.
        if ! wait_for_health "$LIVE_URL" "nous-ergon-live [python-parity swap]" \
            || ! wait_for_health "$DASH_API_URL" "crucible-dash-api [python-parity swap]"; then
            if _rollback_venv; then
                fail "python-parity self-heal: post-swap health gate failed on $SSOT_PYVER_MAJOR_MINOR venv — ROLLED BACK to previous venv successfully, both services healthy again on old venv"
            else
                fail "python-parity self-heal: post-swap health gate failed on $SSOT_PYVER_MAJOR_MINOR venv AND rollback also failed — box may have NO working venv, manual intervention required NOW"
            fi
        fi
        log "OK   Python-parity self-heal: both services healthy on $SSOT_PYVER_MAJOR_MINOR"

        # requirements.txt is already installed fresh into the new venv
        # above (it must be, to build a working venv at all) — skip §1's
        # state-compare-gated pip install this run so we don't redundantly
        # reinstall into the venv we just built, and record the stamp §1
        # compares against (same path as REQUIREMENTS_STAMP below) so the
        # next deploy's state-compare reflects reality.
        mkdir -p /etc/dashboard-deploy || fail "python-parity self-heal: mkdir stamp dir"
        cp "$REPO_DIR/requirements.txt" /etc/dashboard-deploy/requirements.txt.installed \
            || fail "python-parity self-heal: update requirements stamp"
        SKIP_REQUIREMENTS_INSTALL=1
    fi
fi

# ── 1. Refresh deps (as the owning user) ────────────────────────────────────
# State-compare (config#2338), not commit-range diff: a stamp file records
# the requirements.txt content that was installed last time this block ran.
# If a deploy is skipped/fails, the stamp simply stays stale — the NEXT
# deploy compares the repo's current requirements.txt against the stamp
# (not against `HEAD~1`), so it doesn't matter how many commits were missed
# in between. Steady-state (stamp already matches repo) stays a single
# `cmp -s` — no pip invocation at all.
REQUIREMENTS_STAMP="/etc/dashboard-deploy/requirements.txt.installed"
# Gate on the venv INTERPRETER being executable, not on the presence of the
# `.venv/bin/pip` console-script wrapper. That wrapper carries an absolute-path
# `#!` shebang baked in by `venv`/`pip` at build time (config#2835 class); if
# the venv was ever relocated or the wrapper otherwise went stale, the file
# still EXISTS (so a `-f` test passes) but `env` fails to execve it with
# `env: '.venv/bin/pip': No such file or directory` (rc=127) — the exact
# 2026-07-18 Deploy false-red (run 29654297139, config#2938 krepis bump). The
# pip MODULE in site-packages is unaffected, so we invoke pip as
# `.venv/bin/python -m pip` below (shebang-immune) and only need the
# interpreter itself to be runnable here.
if [ "${SKIP_REQUIREMENTS_INSTALL:-0}" != "1" ] && [ -x ".venv/bin/python" ] && [ -f "requirements.txt" ]; then
    if file_state_stale "$REQUIREMENTS_STAMP" "requirements.txt"; then
        log "requirements.txt differs from last-installed stamp — pip install"
        # requirements.txt is a uv-compiled lockfile. It is compiled in CI
        # (GH runner, currently Python 3.12) but INSTALLED here against the
        # box venv — if the two interpreters differ, a version that resolves
        # cleanly for the compiler can be un-installable here (Requires-Python
        # >=3.11 pins like numpy 2.4.6 / pandas 3.0.3 ship no <3.11 wheel).
        # Log the venv interpreter up front so a mismatch is visible in the
        # SSM/CI output rather than inferred (2026-07-17 numpy/pandas parity
        # incident: config#1592-sibling — a hand-patched numpy pin masked that
        # pandas 3.0.3 carries the same >=3.11 floor; the real failure lived
        # only in $LOG on the box, invisible to CI/ci-watch).
        log "venv python -> $(sudo -u ec2-user .venv/bin/python --version 2>&1)"

        # TMPDIR fix (config#2792/#2736, 2026-07-17): pip has NO dedicated
        # option for its build/download scratch space — it always uses
        # tempfile.gettempdir(), i.e. $TMPDIR or /tmp. On this box, /tmp is a
        # 957MB tmpfs (small, RAM-backed, and shared with unrelated
        # box-resident state — morning-signal scratch files, research.db,
        # etc.), while / has 16G+ free. A full-closure install of this lock
        # (pandas/pyarrow/numpy/pillow/streamlit all downloading+building
        # concurrently) can overflow that 957M tmpfs and fail with
        # `OSError: [Errno 28] No space left on device` even though the real
        # root disk never gets close to full. This was mistaken for "box pip
        # 22.3.1 / Python 3.11 can't install the new uv lockfile" (config#2736)
        # — live SSM reproduction on i-09b539c844515d549 disproved that: the
        # IDENTICAL install, with pip 22.3.1 on Python 3.11.14 unchanged,
        # succeeds cleanly once TMPDIR points at a directory on the root
        # filesystem instead of the tmpfs. Point pip's scratch dir at the
        # root filesystem so its space use is bounded by the 16G+ free there,
        # not the 957M tmpfs.
        PIP_TMPDIR="$REPO_DIR/.pip-tmp"
        rm -rf "$PIP_TMPDIR"
        sudo -u ec2-user mkdir -p "$PIP_TMPDIR" || fail "mkdir pip tmpdir $PIP_TMPDIR"

        # Pre-pip fail-loud disk guards. Two distinct, both-real risk classes:
        #   (a) the CURRENT failure mode — TMPDIR's own filesystem (now the
        #       root fs via PIP_TMPDIR above) fills. Checked against
        #       PIP_TMPDIR specifically (not assumed to be "/") so this stays
        #       correct if TMPDIR is ever repointed elsewhere.
        #   (b) the OLD/dormant failure mode — root "/" itself fills
        #       (config#2227 class). Still checked directly since PIP_TMPDIR
        #       living on "/" today doesn't guarantee it always will.
        # Threshold 90% mirrors config#2227's disk-alarm threshold. Message
        # is self-classifying from SSM stdout alone (config#2792) — no
        # console-spelunking needed to tell "disk full" from "resolver error".
        for guard_path in "$PIP_TMPDIR" "/"; do
            guard_pcent="$(df --output=pcent "$guard_path" 2>/dev/null | tail -1 | tr -dc '0-9')"
            guard_mount="$(df --output=target "$guard_path" 2>/dev/null | tail -1 | tr -d ' ')"
            if [ -n "$guard_pcent" ] && [ "$guard_pcent" -ge 90 ]; then
                fail "DISK FULL — ${guard_pcent}% used on ${guard_mount:-$guard_path}, deploy aborted before pip (config#2227/#2792/#2736 class; a rerun cannot heal this without freeing space)"
            fi
        done

        # Capture pip's combined output (drop --quiet: we KEEP the detail),
        # tee the tail to stdout on failure so the REAL pip error reaches SSM
        # StandardOutputContent (and thus CI + ci-watch), never buried in $LOG.
        # Fail-loud: a real failure is made LOUDER here, never quieter.
        PIP_OUT=$(sudo -u ec2-user env TMPDIR="$PIP_TMPDIR" .venv/bin/python -m pip install -r requirements.txt 2>&1)
        PIP_RC=$?
        printf '%s\n' "$PIP_OUT" >>"$LOG"
        rm -rf "$PIP_TMPDIR"
        if [ $PIP_RC -ne 0 ]; then
            log "pip install FAILED (rc=$PIP_RC) — last 40 lines of pip output:"
            printf '%s\n' "$PIP_OUT" | tail -40
            fail "pip install requirements.txt"
        fi
        # Record what was just installed so the next run's state-compare
        # gate (config#2338) is against reality, not a commit range.
        mkdir -p "$(dirname "$REQUIREMENTS_STAMP")" || fail "mkdir requirements stamp dir"
        cp requirements.txt "$REQUIREMENTS_STAMP" || fail "update requirements.txt stamp"

        # Streamlit content-hashed static chunks (PlotlyChart.<hash>.js class,
        # 2026-08-02): a requirements.txt change is the only signal that the
        # on-disk /static/js/* set may have rotated. Best-effort purge the CF
        # edge for the three Streamlit hostnames so a sticky immutable entry
        # from the previous pin cannot outlive the install. Failures here are
        # WARN-only — the box has no Cache-Purge token today (SSM params are
        # Access-scoped); the durable edge path is the streamlit-static-bypass
        # Worker (nous-ergon-ops/cloudflare/). Manual/one-shot purge:
        # .github/workflows/purge-streamlit-static-cache.yml.
        if [ -x "$REPO_DIR/infrastructure/purge_streamlit_static_cache.sh" ]; then
            if bash "$REPO_DIR/infrastructure/purge_streamlit_static_cache.sh" >>"$LOG" 2>&1; then
                log "OK   streamlit static CF cache purge (post-requirements install)"
            else
                log "WARN streamlit static CF cache purge failed (non-fatal; see $LOG) — Worker bypass / manual purge still covers the class"
            fi
        fi
    fi
    # NOTE: nousergon-lib (renamed from alpha-engine-lib at v0.60.0) is
    # TAG-pinned in requirements.txt (@vX.Y.Z), not @main, so the
    # requirements.txt-diff-triggered install above is the correct and
    # sufficient refresh path — a version bump always changes requirements.txt.
    # A prior unconditional `pip install --upgrade alpha-engine-lib` block
    # lived here from the @main era; post-rename it matched only a stale
    # comment and tried to upgrade a dist name that no longer exists, emitting
    # a misleading "WARN alpha-engine-lib upgrade failed" every deploy. Removed.
fi

# ── 1b. Package-version-drift check (config#3157) ──────────────────────────
# The state-compare gate above only guards against a MISSED pip install; it
# says nothing about whether the venv's INSTALLED krepis/nousergon-lib
# actually satisfies what requirements.in currently declares. That's exactly
# how the box ran krepis 0.14.0 for days after the repo's floor said
# `krepis[openai]>=0.16.2` — the stamp/install machinery never asked the
# reverse question, and the drift was only caught by a human manually
# running `krepis.__version__`. Run this every deploy (not just when the
# install block above ran) so an out-of-band venv desync — a manual pip
# install, a venv restored from an older snapshot, or the §0 self-heal
# venv-rebuild path using a stale requirements.txt — is also caught, not
# just a missed install. Uses the box venv's own interpreter so the
# versions checked are the ones actually live for the running services.
if [ -x ".venv/bin/python" ]; then
    if ! sudo -u ec2-user .venv/bin/python infrastructure/check_package_drift.py 2>>"$LOG"; then
        tail -20 "$LOG"
        fail "package-version drift detected (krepis/nousergon-lib vs requirements.in) — see check_package_drift output above"
    fi
    log "OK   package-version drift check (krepis/nousergon-lib match requirements.in)"
else
    log "WARN package-version drift check skipped — no .venv/bin/python"
fi

# ── 2b. Re-install morning-signal watchdog if its wrapper/units changed ────
# The freshness watchdog is a /usr/local/bin wrapper + systemd units installed
# OUT of the repo tree by install-morning-signal-watchdog.sh. Unlike the
# streamlit services (restarted every deploy) it had NO auto-deploy, so a repo
# edit silently failed to reach the box. That bit us: the wrapper's alert-publish
# call was migrated alpha_engine_lib.alerts -> nousergon_lib.alerts in the repo,
# but the installed /usr/local/bin copy stayed on the old name and crashed
# (`_AliasLoader` has no `get_code`) — so a real "episode missing" event went
# unpaged (morning-signal#77).
#
# State-compare (config#2338), not commit-range diff: compare each
# repo-tracked source file directly against its installed on-box copy (same
# src:dst pairs install-morning-signal-watchdog.sh itself copies) instead of
# diffing `HEAD~1..HEAD`. A missed deploy leaves the installed copies stale
# by however many commits — irrelevant here, since the gate only checks
# "does the box currently match the repo", same as §3b-3d below.
WATCHDOG_INFRA="$REPO_DIR/infrastructure"
if any_file_state_stale \
    "$WATCHDOG_INFRA/morning-signal-watchdog.sh:/usr/local/bin/morning-signal-watchdog.sh" \
    "$WATCHDOG_INFRA/alert_py.sh:/usr/local/bin/alert_py.sh" \
    "$WATCHDOG_INFRA/systemd/morning-signal-watchdog.service:/etc/systemd/system/morning-signal-watchdog.service" \
    "$WATCHDOG_INFRA/systemd/morning-signal-watchdog.timer:/etc/systemd/system/morning-signal-watchdog.timer"; then
    log "morning-signal watchdog wrapper/units differ from installed copies — re-installing"
    bash "$REPO_DIR/infrastructure/install-morning-signal-watchdog.sh" >>"$LOG" 2>&1 \
        || fail "install-morning-signal-watchdog.sh"
    log "re-installed morning-signal watchdog"
fi

# ── 2c. Re-install morning-signal core units if they changed ───────────────
# The morning-signal service/timer/drop-ins + the generate-only recovery
# wrapper are box-provisioned out of the repo tree by install-morning-signal.sh
# (they used to be unmanaged box-only units — morning-signal#79).
#
# State-compare (config#2338): same src:dst pairs install-morning-signal.sh
# copies, checked directly against the box instead of via `HEAD~1..HEAD`.
MS_INFRA="$REPO_DIR/infrastructure"
if any_file_state_stale \
    "$MS_INFRA/systemd/morning-signal.service:/etc/systemd/system/morning-signal.service" \
    "$MS_INFRA/systemd/morning-signal.timer:/etc/systemd/system/morning-signal.timer" \
    "$MS_INFRA/systemd/morning-signal-pull.service:/etc/systemd/system/morning-signal-pull.service" \
    "$MS_INFRA/systemd/morning-signal-pull.timer:/etc/systemd/system/morning-signal-pull.timer" \
    "$MS_INFRA/systemd/morning-signal.service.d/10-after-news.conf:/etc/systemd/system/morning-signal.service.d/10-after-news.conf" \
    "$MS_INFRA/systemd/morning-signal.service.d/10-memory.conf:/etc/systemd/system/morning-signal.service.d/10-memory.conf" \
    "$MS_INFRA/systemd/morning-signal.service.d/10-timeout.conf:/etc/systemd/system/morning-signal.service.d/10-timeout.conf" \
    "$MS_INFRA/systemd/morning-signal.service.d/20-router.conf:/etc/systemd/system/morning-signal.service.d/20-router.conf" \
    "$MS_INFRA/systemd/morning-signal.service.d/30-record-peak.conf:/etc/systemd/system/morning-signal.service.d/30-record-peak.conf" \
    "$MS_INFRA/systemd/morning-signal-router-env.conf:/etc/morning-signal/router-env.conf" \
    "$MS_INFRA/morning-signal-recover.sh:/usr/local/bin/morning-signal-recover.sh"; then
    log "morning-signal core units/recovery wrapper differ from installed copies — re-installing"
    bash "$REPO_DIR/infrastructure/install-morning-signal.sh" >>"$LOG" 2>&1 \
        || fail "install-morning-signal.sh"
    log "re-installed morning-signal core units"
fi

# ── 2d. Morning-signal OSS bakeoff units — RETIRED (alpha-engine-config-I9457) ──
# The weekly Phase B shadow-bakeoff (config#1659) is PAUSED at the application
# layer since 2026-08-29 (morning-signal-I165, in the separate `morning-signal`
# repo): its candidate side dispatches straight to OpenRouter with a bare
# ModelSpec, bypassing the krepis router — forbidden by alpha-engine-config-I6367
# and Brian's 2026-08-29 ruling ("no other parallel setups, it should all funnel
# through the krepis router"). `scripts/oss_bakeoff.py::main()` now refuses to
# dispatch unless `MORNING_SIGNAL_BAKEOFF_ALLOW_DIRECT_OPENROUTER=1` is set, and
# the shipped unit never sets it — confirmed live 2026-08-31 via a manual
# `systemctl start`, exit 1, "refusing — the candidate comparison dispatches
# directly to OpenRouter". That is a deliberate, permanent-until-fixed-elsewhere
# refusal, not a transient fault, so leaving the timer installed means it fails
# again every Wednesday and box-health pages again for a condition nothing here
# can repair — the compliant candidate-registration path is tracked at I165 in
# the morning-signal repo, outside this repo's scope.
#
# So this repo retires its half — same idempotent teardown pattern as §3b's
# crucible-dash retirement: a box still running the old units (or a fresh box
# that never saw them) both converge to "not installed" with no manual SSM
# step. The application code and I165 stay in the morning-signal repo; when a
# compliant registration path lands there, re-add this block's install-side
# counterpart (still in git history at infrastructure/install-morning-signal-
# bakeoff.sh, pre-I9457) rather than reintroducing the units blind.
for bakeoff_unit in morning-signal-bakeoff.service morning-signal-bakeoff.timer; do
    if [ -f "/etc/systemd/system/$bakeoff_unit" ]; then
        systemctl stop "$bakeoff_unit" >>"$LOG" 2>&1 || log "WARN stop $bakeoff_unit (retiring anyway)"
        systemctl disable "$bakeoff_unit" >>"$LOG" 2>&1 || log "WARN disable $bakeoff_unit (retiring anyway)"
        rm -f "/etc/systemd/system/$bakeoff_unit"
        log "retired $bakeoff_unit (alpha-engine-config-I9457 / morning-signal-I165)"
    fi
done
systemctl reset-failed morning-signal-bakeoff.service >>"$LOG" 2>&1 || true
systemctl daemon-reload >>"$LOG" 2>&1 || fail "daemon-reload after morning-signal-bakeoff teardown"

# ── 2e. Re-install box-health/hygiene watchdog if its script/units changed ──
#
# `alert_py.sh` is in the pair list below, and its absence is why it is worth a
# note (alpha-engine-config-I7211). The gates here compare a FIXED list of
# src:dst pairs; a file the installer copies but the list omits is invisible to
# the gate, so the installer never runs for it and the file never lands. That
# is what happened on 2026-08-13: crucible-dashboard-PR676 taught three
# installers to place `alert_py.sh` in /usr/local/bin, and merging it changed
# nothing on the box, because every pair in the list was already byte-identical
# and `install-box-health.sh` itself is not a pair. A PR that is correct and
# deploys nothing is the same outcome as a PR that never merged.
#
# The rule the list encodes: every file an installer copies out of the tree
# needs a row here, or the deploy gate cannot see it. Held by
# tests/test_dash_deploy_infra.py::test_every_out_of_tree_copy_has_a_deploy_gate_pair.
# box_health.sh + box_hygiene.sh + their units + the journald size cap are
# /usr/local/bin + /etc provisioned OUT of the repo tree by
# install-box-health.sh (config#2227).
#
# State-compare (config#2338): same src:dst pairs install-box-health.sh
# copies (including the journald drop-in, which install-box-health.sh itself
# already state-compares internally before restarting journald).
BOX_HEALTH_INFRA="$REPO_DIR/infrastructure"
MEMORY_BUNDLE_LIVE="/usr/local/lib/box-health-memory/current"

# The manifest is DERIVED from budget.yaml, so no src:dst file pair can see it
# go stale: a change that only edits budget.yaml (a new service, a port, a
# timer threshold) leaves every file below byte-identical, the installer never
# runs, and the watchdog keeps its previous registry indefinitely.
#
# So compare DESIRED against ACTUAL — render the manifest and diff it against
# the installed copy — rather than comparing inputs. Verified live 2026-07-28:
# config-I5209 merged and deployed with box_health.sh updated correctly, while
# the installed manifest still carried none of its timer thresholds.
#
# Fails SAFE: any render error returns "stale", so the installer runs and fails
# loudly there, rather than a broken generator silently reading as up-to-date.
# MANIFEST_DST is overridable so this predicate can be exercised against a
# fixture instead of the live /etc path — see test_deploy_manifest_gate.sh.
MANIFEST_DST="${MANIFEST_DST:-/etc/alpha-engine/box-services.conf}"
manifest_stale() {
    # Rendered to a temp FILE, then cmp'd file-to-file. Deliberately neither
    # $(...) nor a pipe:
    #   - command substitution strips trailing newlines, so the render would
    #     never match the installed file and this would report "stale" on every
    #     single deploy — a gate that is always true is not a gate. (Caught by
    #     test_deploy_manifest_gate.sh, which is why it exists.)
    #   - `gen | cmp -s -` reintroduces the SIGPIPE-under-pipefail hazard this
    #     script documents at length in paths_changed() above.
    local tmp rc
    tmp=$(mktemp) || return 0
    python3 "$BOX_HEALTH_INFRA/generate-box-manifest.py" --stdout > "$tmp" 2>/dev/null
    rc=$?
    if [ "$rc" -ne 0 ] || [ ! -s "$tmp" ]; then
        rm -f "$tmp"
        return 0
    fi
    cmp -s "$tmp" "$MANIFEST_DST"
    rc=$?
    rm -f "$tmp"
    [ "$rc" -eq 0 ] && return 1
    return 0
}

if manifest_stale || any_file_state_stale \
    "$BOX_HEALTH_INFRA/box_health.sh:/usr/local/bin/box_health.sh" \
    "$BOX_HEALTH_INFRA/box_hygiene.sh:/usr/local/bin/box_hygiene.sh" \
    "$BOX_HEALTH_INFRA/alert_py.sh:/usr/local/bin/alert_py.sh" \
    "$BOX_HEALTH_INFRA/lib/workload-pause.sh:/usr/local/bin/workload-pause.sh" \
    "$BOX_HEALTH_INFRA/workload_pauses.py:/usr/local/bin/workload_pauses.py" \
    "$BOX_HEALTH_INFRA/check_memory_budget.py:$MEMORY_BUNDLE_LIVE/check_memory_budget.py" \
    "$BOX_HEALTH_INFRA/workload_pauses.py:$MEMORY_BUNDLE_LIVE/workload_pauses.py" \
    "$BOX_HEALTH_INFRA/batch_memory.py:$MEMORY_BUNDLE_LIVE/batch_memory.py" \
    "$BOX_HEALTH_INFRA/contracts/batch-memory.schema.json:$MEMORY_BUNDLE_LIVE/contracts/batch-memory.schema.json" \
    "$BOX_HEALTH_INFRA/systemd_memory.py:$MEMORY_BUNDLE_LIVE/systemd_memory.py" \
    "$BOX_HEALTH_INFRA/systemd/resource-limits/budget.yaml:$MEMORY_BUNDLE_LIVE/systemd/resource-limits/budget.yaml" \
    "$BOX_HEALTH_INFRA/emit_box_health_hygiene.py:/usr/local/bin/emit_box_health_hygiene.py" \
    "$BOX_HEALTH_INFRA/systemd/box-health.service:/etc/systemd/system/box-health.service" \
    "$BOX_HEALTH_INFRA/systemd/box-health.timer:/etc/systemd/system/box-health.timer" \
    "$BOX_HEALTH_INFRA/systemd/box-hygiene.service:/etc/systemd/system/box-hygiene.service" \
    "$BOX_HEALTH_INFRA/systemd/box-hygiene.timer:/etc/systemd/system/box-hygiene.timer" \
    "$BOX_HEALTH_INFRA/systemd/box-state-backup.service:/etc/systemd/system/box-state-backup.service" \
    "$BOX_HEALTH_INFRA/systemd/box-state-backup.timer:/etc/systemd/system/box-state-backup.timer" \
    "$BOX_HEALTH_INFRA/systemd/journald-size-cap.conf:/etc/systemd/journald.conf.d/size-cap.conf"; then
    log "box-health/hygiene script, units, or generated manifest differ from installed copies — re-installing"
    bash "$REPO_DIR/infrastructure/install-box-health.sh" >>"$LOG" 2>&1 \
        || fail "install-box-health.sh"
    log "re-installed box-health/hygiene"
fi

# ── 2f. Route every remaining out-of-tree installer (config-I5215) ──────────
#
# WHY THIS BLOCK IS A TABLE AND NOT SIX MORE HAND-WRITTEN GATES
# -------------------------------------------------------------
# Every install-*.sh here provisions files OUTSIDE the git tree — systemd
# units, /usr/local/bin scripts, agent configs, CloudWatch alarms — which a
# `git pull` never touches. Each one says in its own header that it is
# idempotent and should be re-run to apply updates. Six of them were invoked
# by NOTHING automated: not this script, not CI, not boot-pull.
#
# The consequence is not theoretical. install-resource-limits.sh renders both
# the watchdog's manifest AND every unit's MemoryMax=/Restart= drop-in from
# budget.yaml; on 2026-07-28 config-I5209's timer thresholds merged, deployed
# green, and the box's manifest contained none of them (crucible-dashboard
# PR570). The same silence applies to memory caps, the CloudWatch agent
# config, the host alarms, boot-pull's units and the auto-patching config.
#
# Adding a seventh bespoke `if` block per installer is how this file grew past
# 600 lines and how the gaps hid in the first place. One declarative table plus
# one loop means a NEW installer is routed by adding a row — and CI fails if it
# is added without one (tests/test_dash_deploy_infra.py::TestProvisioningScriptRouting).
#
# ROW FORMAT:  <installer>|<mode>|<comma-separated args>
#   files  — desired-vs-actual on `src:dst` pairs, relative to infrastructure/.
#            Strongest form: compares the box's real state to the repo's.
#   stamp  — sha256 of the listed INPUT files vs a recorded stamp. For
#            installers whose output is not a local file (CloudWatch alarms) or
#            is rendered per-unit from a spec (the resource-limit drop-ins), so
#            there is no single dst to compare. Weaker: it proves the installer
#            ran for these inputs, not that the result still stands. Hand-edits
#            to installed units are caught by systemd-unit-drift-check.timer,
#            which is the complementary control.
INFRA="$REPO_DIR/infrastructure"
STAMP_DIR="/etc/alpha-engine/installer-stamps"

ROUTED_INSTALLERS=(
  # The launcher pair is load-bearing for the I8734 cutover, not just drift:
  # an OLD boot-pull.sh mid-run when this commit merges copies the new unit
  # (ExecStart=/usr/local/sbin/boot-pull-launcher.sh) without installing the
  # launcher, leaving the unit files matching — only this pair re-runs the
  # installer then (alpha-engine-config-I8734).
  "install-boot-pull.sh|files|boot-pull-launcher.sh:/usr/local/sbin/boot-pull-launcher.sh,systemd/boot-pull.service:/etc/systemd/system/boot-pull.service,systemd/boot-pull.timer:/etc/systemd/system/boot-pull.timer"
  "install-scan-unlisted-state.sh|files|systemd/scan-unlisted-state.service:/etc/systemd/system/scan-unlisted-state.service,systemd/scan-unlisted-state.timer:/etc/systemd/system/scan-unlisted-state.timer"
  "install-substrate-health-daily.sh|files|systemd/substrate-health-daily.service:/etc/systemd/system/substrate-health-daily.service,systemd/substrate-health-daily.timer:/etc/systemd/system/substrate-health-daily.timer,systemd/alert-on-failure@.service:/etc/systemd/system/alert-on-failure@.service"
  # STAMP, not files, and the reason is not obvious: the installer writes its
  # config to CFG_DST and then calls `amazon-cloudwatch-agent-ctl -a
  # fetch-config -c file:CFG_DST`, which CONSUMES that file and rebuilds the
  # .d directory with its own `file_`-prefixed copy (the box carries
  # file_file_amazon-cloudwatch-agent.json). CFG_DST is therefore a staging
  # path that never persists, so a files-mode gate on it reads stale forever
  # and would restart the CloudWatch agent on every single deploy. Caught by
  # running the gate against the live box before merge, not by inspection.
  "install-cloudwatch-agent-config.sh|stamp|cloudwatch-agent.json,emit_oom_metric.sh,systemd/emit-oom-metric.service,systemd/emit-oom-metric.timer,emit_service_memory.sh,systemd/emit-service-memory.service,systemd/emit-service-memory.timer,systemd/resource-limits/budget.yaml,install-cloudwatch-agent-config.sh"
  "install-auto-patching.sh|files|dnf-automatic.conf:/etc/dnf/automatic.conf,systemd/dnf-automatic-alert.conf:/etc/systemd/system/dnf-automatic.service.d/10-alert.conf,reboot_if_needed.sh:/usr/local/bin/reboot_if_needed.sh,alert_py.sh:/usr/local/bin/alert_py.sh,systemd/reboot-if-needed.service:/etc/systemd/system/reboot-if-needed.service,systemd/reboot-if-needed.timer:/etc/systemd/system/reboot-if-needed.timer"
  # Drop-ins are rendered per-unit into /etc/systemd/system/<unit>.d/, so there
  # is no single dst pair; budget.yaml plus the renderer fully determine them.
  "install-resource-limits.sh|stamp|systemd/resource-limits/budget.yaml,install-resource-limits.sh"
)

# Declared manual-only provisioning scripts, as `name|reason`. CI requires
# every script that provisions state outside the git tree to appear here, in
# ROUTED_INSTALLERS above, or in a GitHub workflow — so a new one cannot be
# added and silently never run (tests/test_dash_deploy_infra.py).
#
# install-host-alarms.sh is NOT here: it runs in deploy.yml with the OIDC role,
# which is where it always belonged (config-I5211). It cannot run HERE — the
# instance role deliberately lacks cloudwatch:PutMetricAlarm, because a host
# that can rewrite its own alarms can disable its own detection.
MANUAL_ONLY_INSTALLERS=(
  # Half of an unlanded migration, deliberately not automated YET.
  #
  # This script creates thirteen svc-<service> accounts and reassigns file
  # ownership across seventeen checkouts. Its other half is budget.yaml's
  # `user:` fields, which the renderer turns into User= lines. On 2026-07-28
  # the `user:` half merged alone — this script was named create-* while the
  # routing guard globbed install-*, so nothing invoked it — and every unit
  # that restarted died with 217/USER (alpha-engine-config-I4791).
  #
  # It stays manual-only until the migration is re-landed deliberately: run it
  # once, confirm `getent passwd svc-<name>` resolves for all thirteen AND that
  # each service can still read its own checkout, THEN re-add the `user:`
  # fields and move this to ROUTED_INSTALLERS in the same PR. Routing it now
  # would run an unrehearsed ownership migration unattended on a deploy, which
  # is the same class of mistake in the opposite direction.
  "create-service-users.sh|unlanded per-service-user migration (alpha-engine-config-I4791); must be run and verified by hand, then routed together with budget.yaml's user: fields"
)


installer_inputs_digest() {   # INPUT [INPUT...] -> sha256, empty on any error
    local f
    for f in "$@"; do [ -r "$f" ] || return 1; done
    cat "$@" | sha256sum | cut -d' ' -f1
}

installer_stamp_stale() {     # NAME INPUT [INPUT...]
    local name="$1"; shift
    local want have
    # Fail SAFE: an unreadable input reads as stale, so the installer runs and
    # fails loudly there rather than being silently skipped forever.
    want=$(installer_inputs_digest "$@") || return 0
    [ -n "$want" ] || return 0
    have=$(cat "$STAMP_DIR/$name" 2>/dev/null)
    [ "$want" = "$have" ] && return 1
    return 0
}

installer_stamp_write() {     # NAME INPUT [INPUT...]
    local name="$1"; shift
    local digest
    digest=$(installer_inputs_digest "$@") || return 0
    mkdir -p "$STAMP_DIR"
    printf '%s\n' "$digest" > "$STAMP_DIR/$name"
}

_budget_reinstalled=0
for _row in "${ROUTED_INSTALLERS[@]}"; do
    _name="${_row%%|*}"
    _rest="${_row#*|}"
    _mode="${_rest%%|*}"
    _args="${_rest#*|}"

    _stale=1
    _inputs=()
    case "$_mode" in
        files)
            _pairs=()
            IFS=',' read -ra _raw <<< "$_args"
            for _p in "${_raw[@]}"; do _pairs+=("$INFRA/${_p%%:*}:${_p#*:}"); done
            any_file_state_stale "${_pairs[@]}" && _stale=0
            ;;
        stamp)
            IFS=',' read -ra _raw <<< "$_args"
            for _i in "${_raw[@]}"; do _inputs+=("$INFRA/$_i"); done
            installer_stamp_stale "$_name" "${_inputs[@]}" && _stale=0
            ;;
        *)
            log "WARN unknown installer routing mode '$_mode' for $_name — treating as stale"
            _stale=0
            ;;
    esac

    if [ "$_stale" -eq 0 ]; then
        log "$_name: installed state differs from repo — re-installing"
        bash "$INFRA/$_name" >>"$LOG" 2>&1 || fail "$_name"
        # Stamp only AFTER a successful run, so a failed install re-runs next
        # deploy instead of being recorded as done.
        [ "$_mode" = "stamp" ] && installer_stamp_write "$_name" "${_inputs[@]}"
        log "re-installed $_name"
        # budget.yaml is the T1-4 registry; a re-render means dispositions may
        # have changed and the nightly backup must catch up THIS deploy.
        [ "$_name" = "install-resource-limits.sh" ] && _budget_reinstalled=1
    fi
done

# ── 2g. Catch up box-state-backup after a registry fix ───────────────────────
# The timer fires at 03:40 UTC. A budget.yaml disposition repair that lands
# mid-day (e.g. metron personal.sqlite replicate→external after the Neon
# cutover) would otherwise leave box-health paging CRITICAL until the next
# calendar fire — merge alone must clear it.
#
# Gate on budget reinstall, NOT on systemd Result. Verified 2026-08-05 on
# PR626 deploy: install-box-health.sh / daemon-reload cleared Result=exit-code
# to success BEFORE this block ran, so a Result!=success gate skipped the
# catch-up while the registry fix was the whole point of the deploy.
# Non-fatal: a catch-up failure leaves the timer to retry.
_backup_result=$(systemctl show -p Result --value box-state-backup.service 2>/dev/null || true)
if [ "$_budget_reinstalled" -eq 1 ] || { [ -n "$_backup_result" ] && [ "$_backup_result" != "success" ]; }; then
    log "box-state-backup catch-up (budget_reinstalled=$_budget_reinstalled Result=${_backup_result:-empty})"
    if systemctl start box-state-backup.service >>"$LOG" 2>&1; then
        log "box-state-backup catch-up OK (Result=$(systemctl show -p Result --value box-state-backup.service 2>/dev/null))"
    else
        log "box-state-backup catch-up FAILED (non-fatal; timer retries at next OnCalendar)"
    fi
fi

# ── 3. Retire the legacy private Streamlit runtime ────────────────────────
# Keep a persistent mask across boots and checkout rollbacks. The source app
# remains a reference. Only remove the obsolete base unit and its generated
# budget drop-in. The public live app and modern dashboard remain deployed.
retire_legacy_dashboard() {
    local unit=dashboard.service
    local unit_file="/etc/systemd/system/$unit"
    local state
    if [ "$(readlink "$unit_file" 2>/dev/null)" != /dev/null ]; then
        if [ -e "$unit_file" ] || [ -L "$unit_file" ]; then
            systemctl disable --now "$unit" 2>>"$LOG" || return 1
            rm -f -- "$unit_file" || return 1
        fi
        systemctl mask "$unit" 2>>"$LOG" || return 1
    fi
    rm -f -- "/etc/systemd/system/$unit.d/99-resource-limits.conf" || return 1
    state=$(systemctl show -p ActiveState --value "$unit" 2>>"$LOG") || return 1
    [ "$(readlink "$unit_file")" = /dev/null ] && [ "$state" = inactive ]
}
retire_legacy_dashboard || fail "retire legacy dashboard.service (expected masked and inactive)"
log "OK   legacy dashboard.service masked and inactive"

# ── 3a. Self-provision and restart the public live Streamlit unit ──────────
LIVE_UNIT_SRC="$REPO_DIR/live/infrastructure/nous-ergon-live.service"
LIVE_UNIT_DST="/etc/systemd/system/nous-ergon-live.service"
if [ ! -f "$LIVE_UNIT_DST" ] || ! cmp -s "$LIVE_UNIT_SRC" "$LIVE_UNIT_DST"; then
    cp "$LIVE_UNIT_SRC" "$LIVE_UNIT_DST" 2>>"$LOG" || fail "install nous-ergon-live unit"
    systemctl daemon-reload 2>>"$LOG" || fail "daemon-reload for nous-ergon-live"
    systemctl enable nous-ergon-live 2>>"$LOG" || fail "enable nous-ergon-live"
    log "installed/refreshed nous-ergon-live.service unit"
fi

systemctl restart nous-ergon-live 2>>"$LOG" || fail "restart nous-ergon-live"
log "restarted nous-ergon-live.service"

# ── 3b. Crucible /dash Streamlit skin (config#1957) — RETIRED (config#1973) ──
# The Streamlit skin was kept running on :8504 only as the 9-D cutover's
# one-line-rollback safety net (nginx /dash routed to :3002 the Next.js
# surface from 2026-07-08). It was never
# reverted to during the soak week (~2026-07-15) and the repo's
# infrastructure/crucible-dash.service source is now gone (dash/ removed
# alongside it) — teardown here mirrors the self-provision idempotency of
# §3/§3c/§3d: a box still running the old unit (or a fresh box that never
# saw it) both converge to "not installed" with no manual SSM step.
if [ -f /etc/systemd/system/crucible-dash.service ]; then
    systemctl stop crucible-dash 2>>"$LOG" || log "WARN stop crucible-dash (retiring anyway)"
    systemctl disable crucible-dash 2>>"$LOG" || log "WARN disable crucible-dash (retiring anyway)"
    rm -f /etc/systemd/system/crucible-dash.service
    systemctl daemon-reload 2>>"$LOG" || fail "daemon-reload after crucible-dash teardown"
    log "retired crucible-dash.service (config#1973 Streamlit-skin retirement)"
fi

# ── 3c. Crucible dash-api service (config#1973 9-B) — same idempotent
# self-provision pattern as 3b.
API_UNIT_SRC="$REPO_DIR/infrastructure/crucible-dash-api.service"
API_UNIT_DST="/etc/systemd/system/crucible-dash-api.service"
if [ ! -f "$API_UNIT_DST" ] || ! cmp -s "$API_UNIT_SRC" "$API_UNIT_DST"; then
    cp "$API_UNIT_SRC" "$API_UNIT_DST" 2>>"$LOG" || fail "install crucible-dash-api unit"
    systemctl daemon-reload 2>>"$LOG" || fail "daemon-reload for crucible-dash-api"
    systemctl enable crucible-dash-api 2>>"$LOG" || fail "enable crucible-dash-api"
    log "installed/refreshed crucible-dash-api.service unit"
fi
sleep 1
systemctl restart crucible-dash-api 2>>"$LOG" || fail "restart crucible-dash-api"
log "restarted crucible-dash-api.service"

# ── 3d. Crucible dash-web (Next.js, config#1973 9-C) ───────────────────────
# Build only when dash-web/ changed (or no build exists yet) — npm ci +
# next build are the expensive steps; unit self-provision mirrors 3b/3c.
WEB_DIR="$REPO_DIR/dash-web"
if [ -d "$WEB_DIR" ]; then
    # Node-parity guard (config#2711): CI builds dash-web against the major
    # pinned in dash-web/.nvmrc, but this box's `npm`/`node` on PATH was
    # never tied to that same source of truth — a CI-green major (e.g. next
    # 15->16, which needs Node >=20.9) can still silently fail or misbuild
    # here if the box runs a different major. Fail loud BEFORE the build so
    # a mismatch surfaces as a clear deploy error instead of a silent or
    # confusing on-box build failure.
    if [ -f "$WEB_DIR/.nvmrc" ]; then
        REQUIRED_NODE_MAJOR="$(tr -dc '0-9' < "$WEB_DIR/.nvmrc")"
        BOX_NODE_VERSION="$(sudo -u ec2-user node --version 2>/dev/null || true)"
        BOX_NODE_MAJOR="$(printf '%s' "$BOX_NODE_VERSION" | sed -n 's/^v\([0-9]\+\)\..*/\1/p')"
        if [ -z "$BOX_NODE_MAJOR" ]; then
            fail "dash-web Node-parity guard: could not determine box node --version (got '$BOX_NODE_VERSION') — install Node or fix PATH for ec2-user"
        elif [ "$BOX_NODE_MAJOR" != "$REQUIRED_NODE_MAJOR" ]; then
            fail "dash-web Node-parity guard: box runs node $BOX_NODE_VERSION (major $BOX_NODE_MAJOR) but dash-web/.nvmrc requires major $REQUIRED_NODE_MAJOR — upgrade the box's Node to $REQUIRED_NODE_MAJOR.x, or if the box is intentionally staying put, edit dash-web/.nvmrc (and CI's setup-node step, which reads the same file) to match the box's actual major"
        fi
    fi
    if paths_changed "${CURRENT_SHA}~1" "$CURRENT_SHA" dash-web/ || [ ! -d "$WEB_DIR/.next" ]; then
        log "dash-web changed (or unbuilt) — npm ci + next build"
        sudo -u ec2-user bash -c "cd '$WEB_DIR' && npm ci --no-audit --no-fund && npm run build" >>"$LOG" 2>&1             || fail "dash-web npm build"
        log "dash-web built"
    fi
    WEB_UNIT_SRC="$REPO_DIR/infrastructure/crucible-dash-web.service"
    WEB_UNIT_DST="/etc/systemd/system/crucible-dash-web.service"
    if [ ! -f "$WEB_UNIT_DST" ] || ! cmp -s "$WEB_UNIT_SRC" "$WEB_UNIT_DST"; then
        cp "$WEB_UNIT_SRC" "$WEB_UNIT_DST" 2>>"$LOG" || fail "install crucible-dash-web unit"
        systemctl daemon-reload 2>>"$LOG" || fail "daemon-reload for crucible-dash-web"
        systemctl enable crucible-dash-web 2>>"$LOG" || fail "enable crucible-dash-web"
        log "installed/refreshed crucible-dash-web.service unit"
    fi
    sleep 1
    systemctl restart crucible-dash-web 2>>"$LOG" || fail "restart crucible-dash-web"
    log "restarted crucible-dash-web.service"
fi

# ── 4. Health check ─────────────────────────────────────────────────────────
# Streamlit's /_stcore/health returns 200 OK with body "ok" once the
# server is ready. Give it up to 30s per service to bind the port.
# (wait_for_health itself is defined near the top of this script, above §0,
# so the Python-parity self-heal can reuse it post-restart.)

# Use the same runtime health gates after a deploy and after a revert.
check_deployed_apps() {
    local suffix="$1"
    health_failed=""
    wait_for_health "$LIVE_URL" "nous-ergon-live$suffix" || health_failed="live"
    wait_for_health "$DASH_API_URL" "crucible-dash-api$suffix" \
        || health_failed="${health_failed:+$health_failed,}dash-api"
    if [ -d "$REPO_DIR/dash-web" ]; then
        wait_for_health "$DASH_WEB_URL" "crucible-dash-web$suffix" \
            || health_failed="${health_failed:+$health_failed,}dash-web"
    fi
    [ -z "$health_failed" ]
}

# revert_to_last_good REASON — roll the box back to the last sha OBSERVED
# healthy here, re-run the provisioning that tracks the tree, and alert.
#
# Policy T1-3 sets the floor: "pinned-SHA deploy, health check after restart,
# automatic revert to the previous SHA on failure." Health checks existed; the
# revert did not, so a bad merge left the box broken until a human noticed.
#
# Deliberately NOT a full re-run of this script. Re-invoking deploy-on-merge on
# the reverted tree could fail the same way and recurse; this does the minimum
# that makes the rollback real — restore the tree, re-provision from it,
# restart the services — and then alerts a human either way. A rollback that
# needs a human is fine; a rollback that loops is not.
revert_to_last_good() {
    local reason="$1" good
    good=$(cat "$LAST_GOOD_SHA_FILE" 2>/dev/null)

    case "$good" in
        ''|*[!0-9a-f]*)
            # No stamp yet (first deploy after this shipped) or a corrupt one.
            # Reverting to a guess is worse than not reverting: it could move
            # the box somewhere never validated. Alert and stop.
            log "FAIL $reason — and no usable last-good sha recorded, so NOT reverting"
            "$ALERT_PY" -m krepis.alerts publish \
                --message "dashboard deploy FAILED health check ($reason) at $CURRENT_SHA. No last-good sha on file — box left as-is, manual intervention needed." \
                --severity critical --source deploy-on-merge \
                --dedup-key "deploy-revert-nostamp" --dedup-window-min 30 >>"$LOG" 2>&1 || true
            return 1 ;;
    esac

    if [ "$good" = "$CURRENT_SHA" ]; then
        log "FAIL $reason — already at the last-good sha $good, nothing to revert to"
        return 1
    fi

    log "REVERT $reason — rolling back $CURRENT_SHA -> $good"
    # Flocked (config incident 2026-08-27 20:07 UTC, see infrastructure/lib/
    # git-sync-lock.sh): this revert is one of several unsynchronised
    # writers against $REPO_DIR (the SSM deploy body, boot-pull.sh,
    # substrate_health_check_daily.sh also touch it).
    flock -w "$GIT_SYNC_LOCK_WAIT" "$(git_sync_lock_path "$REPO_DIR")" \
        sudo -u ec2-user git -C "$REPO_DIR" reset --hard "$good" >>"$LOG" 2>&1 \
        || { log "REVERT FAILED: git reset to $good did not apply"; return 1; }

    # Re-provision from the reverted tree. Without this the box runs old code
    # under new units — a state neither sha was ever tested in, and worse than
    # either. install-resource-limits.sh renders per-service drop-ins from
    # budget.yaml (including User=, MemoryMax=, sandboxing directives); a
    # revert without re-rendering those drop-ins leaves the box with new-sha
    # units under old-sha code — the exact failure mode of 2026-07-28 run
    # 30404044358, where PR #566's User= migration generated drop-ins
    # referencing nonexistent users, and the rollback's git reset couldn't
    # undo them because the drop-ins live outside the git tree.
    if [ -f "$REPO_DIR/infrastructure/dashboard.service" ]; then
        # Older releases still declare the retired runtime healthy only when
        # active. Keep the installed retirement-aware watchdog and budget.
        log "REVERT retained host controls for the retired dashboard"
    else
        bash "$REPO_DIR/infrastructure/install-resource-limits.sh" >>"$LOG" 2>&1 || true
        bash "$REPO_DIR/infrastructure/install-box-health.sh" >>"$LOG" 2>&1 || true
    fi
    local restart_failed=0
    systemctl restart "${DEPLOY_APPLICATIONS[@]}" >>"$LOG" 2>&1 || restart_failed=1

    if check_deployed_apps " [post-revert]" && [ "$restart_failed" -eq 0 ]; then
        log "REVERT OK — in-service dashboard apps healthy at $good"
    else
        log "REVERT INCOMPLETE — app restart or health failed at $good (restart_failed=$restart_failed, endpoints=${health_failed:-none})"
    fi

    "$ALERT_PY" -m krepis.alerts publish \
        --message "dashboard deploy FAILED at $CURRENT_SHA ($reason) — auto-reverted to $good. The merged commit is NOT live; investigate before re-merging." \
        --severity critical --source deploy-on-merge \
        --dedup-key "deploy-revert-$CURRENT_SHA" --dedup-window-min 30 >>"$LOG" 2>&1 || true
    return 1
}

# ALERT_PY comes from alert_py.sh (config-I7168) — the declared krepis venv,
# not whichever checkout happened to carry a krepis.
:

if ! check_deployed_apps ""; then
    revert_to_last_good "$health_failed health check failed"
    exit 1
fi

# Advance the stamp ONLY here — past every health check. This is what makes the
# recorded sha "observed healthy on this box" rather than "merged".
mkdir -p "$(dirname "$LAST_GOOD_SHA_FILE")" 2>/dev/null || true
printf '%s\n' "$CURRENT_SHA" > "$LAST_GOOD_SHA_FILE" 2>/dev/null \
    || log "WARN could not record last-good sha at $LAST_GOOD_SHA_FILE — auto-revert will not arm"

# ── Prune stale rollback venvs (alpha-engine-config-I8036) ───────────────────
#
# The python-parity self-heal above preserves the outgoing venv at
# $REPO_DIR/.venv-prev-<epoch> so _rollback_venv can restore it, and NOTHING
# ever deleted it. Each self-heal therefore left a permanent ~700 MB copy, with
# the total bounded only by how often that path runs.
#
# Measured 2026-08-21: one such directory, 711 MB, mtime 2026-03-10 — five
# months of rollback window for a swap whose health gate passed the same
# minute. It also carries krepis 0.14.0, which is why
# nous-ergon-ops/.../krepis-venv/co-tenants.yaml declares `.venv-prev-*` as a
# GLOB with `posture: retired`, deliberately counting it rather than filtering
# it out: "a 0.14.0 venv sitting on a shared host is exactly the thing a filter
# makes permanently invisible."
#
# WHY HERE AND NOT IN box_hygiene.sh. box_hygiene.sh states in its own header
# that it deliberately does not touch venvs, and it is right to: it cannot know
# which venv a deploy is mid-swap on. The creating site can — this runs AFTER
# every health gate above has passed, so the venv these back up is not merely
# installed, it is serving traffic.
#
# WHY A WINDOW RATHER THAN DELETING IMMEDIATELY. _rollback_venv only covers
# failures inside the self-heal block. A Python-level regression that passes an
# HTTP health check and surfaces hours later has no automatic path back, and
# rebuilding from requirements.txt is minutes of downtime against seconds for a
# `mv`. Seven days is the manual window; the copy is not a backup and its
# absence after that is not a gap — requirements.txt plus the pin is.
VENV_PREV_RETENTION_DAYS=7
if [ -d "$REPO_DIR" ]; then
    while IFS= read -r stale_venv; do
        [ -n "$stale_venv" ] || continue
        log "pruning rollback venv older than ${VENV_PREV_RETENTION_DAYS}d: $stale_venv ($(du -sh "$stale_venv" 2>/dev/null | cut -f1))"
        rm -rf "$stale_venv" || log "WARN could not remove $stale_venv"
    done < <(find "$REPO_DIR" -maxdepth 1 -type d -name '.venv-prev-*' -mtime "+${VENV_PREV_RETENTION_DAYS}" 2>/dev/null)
fi

log "=== deploy-on-merge completed successfully — sha=$CURRENT_SHA ==="
exit 0
