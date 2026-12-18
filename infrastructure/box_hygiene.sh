#!/bin/bash
# box_hygiene.sh — daily disk-hygiene pass for the dashboard EC2.
#
# The 2026-07-11 outage (config#2227) was the root disk hitting 100% with no
# single hog: package-manager caches (~2.4G npm+bun+pip) regrow on every
# deploy, and uncapped journald had accumulated 535M. journald is now capped
# by journald-size-cap.conf / zz-retention.conf (see below); this script
# reclaims the cache classes on a daily timer so steady-state stays flat.
#
# EVERY USER, NOT JUST ec2-user (alpha-engine-config-I14928). The root disk sat
# at 88-98% from 2026-11-17 and paged critical from 2026-11-29. Measured on the
# box 2026-11-30: /root/.cache/pip was 1.3 GB, plus ec2-user's node-gyp (184 MB)
# and bun (97 MB) caches — this pass cleaned only ec2-user's npm/bun/pip/uv,
# so root's pip cache (every deploy that pip-installs as root) regrew forever,
# and node-gyp was never a class here at all. The pass now walks root and every
# login account (uid >= 1000, see cache_users below) and clears the same
# regenerable classes for each, as that user. It also runs daily rather than
# weekly: a week of regrowth on a 32 GB root is the margin the box no longer has.
# Service accounts with their own state directories (codex-review, uid < 1000)
# are pruned by their owners' units (nous-ergon-ops codex-disk-prune), which
# know when a lane is mid-run.
#
# Deliberately NOT touched: app checkouts, venvs, node_modules — those are
# live deploy surfaces; reclaiming them is a deploy/eviction concern
# (config#2231), not hygiene.
#
# JOURNAL VACUUM (alpha-engine-config-I10612): the vacuum below used to be a
# hardcoded `--vacuum-size=100M`, written when journald was uncapped. Once
# nous-ergon-ops installed a 7-day/1500M retention floor
# (/etc/systemd/journald.conf.d/zz-retention.conf, alpha-engine-config-I10253),
# journald enforces that floor itself and the hardcoded 100M vacuum became the
# ONLY thing still cutting the journal down — it threw away 626MB of history
# on 2026-09-13 the retention floor was supposed to guarantee. The vacuum now
# derives its bounds from the box's own EFFECTIVE journald config (last
# SystemMaxUse=/MaxRetentionSec= wins, exactly as journald resolves it) so
# raising the floor in one place is never silently overridden here.
#
# Runs as root (dnf + journal need it); other users' caches via runuser, so a
# symlink planted in a user's home can never point a root `rm -rf` elsewhere.
# Installed to /usr/local/bin by install-box-health.sh; scheduled by
# box-hygiene.timer (daily). Quiet-ish: per-step one-liners to the journal.
set -uo pipefail

log() { echo "box_hygiene: $*"; }

# journald_effective_value KEY < CAT_CONFIG_TEXT
#   Returns the value of the LAST declared KEY= line across the effective,
#   merged journald config (as `systemd-analyze cat-config systemd/journald.conf`
#   prints it: each drop-in's content concatenated in the same load order
#   journald itself applies, later files winning). This is the same
#   "last one wins" rule systemd-analyze already resolves for us — reading its
#   output rather than re-implementing directory precedence is the point.
#
#   A commented-out or blank assignment (`#SystemMaxUse=...`, `SystemMaxUse=`)
#   is not a declaration and is ignored, which is also what leaves the caller
#   able to tell "explicitly reset to default" apart from "never set".
#
#   Pure function of stdin; no unit conversion is performed — journalctl's
#   --vacuum-size/--vacuum-time accept the identical K/M/G/T and
#   s/min/h/day/week/month/year suffix grammar journald.conf(5) uses, so the
#   raw string is forwarded as-is rather than re-parsed.
journald_effective_value() {
    local key="$1" value=""
    local line lhs rhs
    while IFS= read -r line; do
        line="${line%%#*}"
        [[ "$line" == *=* ]] || continue
        lhs="${line%%=*}"
        lhs="${lhs#"${lhs%%[![:space:]]*}"}"
        lhs="${lhs%"${lhs##*[![:space:]]}"}"
        [ "$lhs" = "$key" ] || continue
        rhs="${line#*=}"
        rhs="${rhs#"${rhs%%[![:space:]]*}"}"
        rhs="${rhs%"${rhs##*[![:space:]]}"}"
        value="$rhs"
    done
    printf '%s' "$value"
}

# cache_users < PASSWD_TEXT
#   Prints `user<TAB>home` for every account whose package caches this pass
#   clears: root, and every login account (uid >= 1000, never nfsnobody's
#   65534) whose home is an absolute path other than "/". Pure function of
#   stdin (`getent passwd` shape) so it is tested without a box
#   (test_box_hygiene_cache_users.sh).
cache_users() {
    awk -F: '($3 == 0 || ($3 >= 1000 && $3 != 65534)) && $6 ~ /^\// && $6 != "/" { print $1 "\t" $6 }'
}

# The regenerable cache classes cleared for each user, relative to $HOME:
# pip, uv, node-gyp (node headers, refetched on demand), bun's install cache
# and npm's content cache. Nothing here is a venv, a node_modules or a checkout.
USER_CACHE_DIRS=(.cache/pip .cache/uv .cache/node-gyp .bun/install/cache .npm/_cacache)

# clear_user_caches USER HOME — as USER, so nothing is removed with root's
# authority inside a home root does not own. One line per user to the journal.
clear_user_caches() {
    local user="$1" home="$2" freed_kb
    [ -d "$home" ] || return 0
    local script='h="$1"; shift; t=0
        for rel in "$@"; do
            d="$h/$rel"
            [ -d "$d" ] && [ ! -L "$d" ] || continue
            k=$(du -sk -- "$d" 2>/dev/null | cut -f1)
            rm -rf -- "$d" 2>/dev/null && t=$((t + ${k:-0}))
        done
        echo "$t"'
    if [ "$user" = root ]; then
        freed_kb=$(bash -c "$script" _ "$home" "${USER_CACHE_DIRS[@]}")
    else
        freed_kb=$(runuser -u "$user" -- bash -c "$script" _ "$home" "${USER_CACHE_DIRS[@]}" 2>/dev/null)
    fi
    log "caches cleared for $user ($home): $(( ${freed_kb:-0} / 1024 ))MB"
}

before_kb=$(df --output=avail / | tail -1 | tr -dc '0-9')

# npm's own cache index for ec2-user (the deploy user), then every user's cache
# classes. Each step is independent — one missing tool must not abort the rest
# (set -e intentionally absent; the recording surface is the per-step line).
runuser -u ec2-user -- bash -c 'npm cache clean --force >/dev/null 2>&1' \
    && log "npm cache cleaned" || log "npm cache clean skipped/failed"
while IFS=$'\t' read -r _user _home; do
    [ -n "$_user" ] || continue
    clear_user_caches "$_user" "$_home"
done < <(getent passwd | cache_users)

dnf clean all >/dev/null 2>&1 && log "dnf cache cleaned" || log "dnf clean failed"

# Container images whose producer marked them disposable (2026-12-18: the root disk
# reached 98% with 263 unused images, 12 GB, mostly per-run CI test images, and
# nothing removed them). Only images labelled DISPOSABLE_IMAGE_LABEL are eligible,
# so an image a service starts with Pull=never, or keeps for rollback, is never
# touched; podman also keeps any image a container uses. Root's store only: the
# producers of disposable images build as root.
DISPOSABLE_IMAGE_LABEL=nousergon.disposable=true
hygiene_failed=0
if command -v podman >/dev/null 2>&1; then
    if _out=$(podman image prune -a -f --filter "label=$DISPOSABLE_IMAGE_LABEL" --filter until=24h 2>&1); then
        log "disposable container images pruned: $(printf '%s' "$_out" | grep -c .)"
    else
        log "FAIL disposable image prune: ${_out//$'\n'/ }"
        hygiene_failed=1
    fi
fi

# Vacuum to the box's OWN effective journald config, never a hardcoded cap —
# see the top-of-file note (alpha-engine-config-I10612).
_effective_journald_conf=$(systemd-analyze cat-config systemd/journald.conf 2>/dev/null)
_max_use=$(printf '%s\n' "$_effective_journald_conf" | journald_effective_value SystemMaxUse)
_retention=$(printf '%s\n' "$_effective_journald_conf" | journald_effective_value MaxRetentionSec)

_vacuum_args=()
[ -n "$_retention" ] && _vacuum_args+=(--vacuum-time="$_retention")
[ -n "$_max_use" ] && _vacuum_args+=(--vacuum-size="$_max_use")

if [ ${#_vacuum_args[@]} -eq 0 ]; then
    log "no SystemMaxUse=/MaxRetentionSec= declared in effective journald config; journald owns the cap, not this vacuum"
else
    journalctl "${_vacuum_args[@]}" >/dev/null 2>&1 && log "journal vacuumed (${_vacuum_args[*]})" \
        || log "journal vacuum failed (${_vacuum_args[*]})"
fi

after_kb=$(df --output=avail / | tail -1 | tr -dc '0-9')
log "reclaimed $(( (after_kb - before_kb) / 1024 ))MB; available now $((after_kb / 1024))MB"
exit "$hygiene_failed"
