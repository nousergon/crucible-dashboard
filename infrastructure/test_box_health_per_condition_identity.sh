#!/bin/bash
# test_box_health_per_condition_identity.sh — regression test for the
# per-condition identity of box_health.sh's critical tier
# (alpha-engine-config-I14071).
#
# Root cause under test: the critical tier published every confirmed line in
# ONE page keyed on the whole SET, so a standing condition changed identity
# whenever an unrelated one came or went. Measured 2026-11-28 on
# i-09b539c844515d549: the disk + console-memory-stall page opened 10:23; at
# 12:23:30 the stall ended, and in that same run the still-standing disk line
# was paged to the channel again as `opened` while the combined page cleared.
#
# WHAT THIS ASSERTS:
#   1. Two conditions found together publish as TWO pages, each under the key a
#      single-condition page has always had (so state rows, dedup markers and
#      clears from before the deploy still pair).
#   2. A condition still present on the next run is `still_open` under the SAME
#      key when another condition ends — never re-opened.
#   3. Only the condition that ENDED gets a terminator; the standing one does not.
#   4. A new condition arriving beside a standing one opens on its own and
#      emits no clear for the standing one.
#   5. Lines whose 64-character key prefix coincides share one page, so two
#      findings never collide into one self-suppressing dedup marker.
#   6. Every confirmed line is still published: nothing is filtered.
#
# Invoked by tests/test_dash_deploy_infra.py; also runnable directly:
#   bash infrastructure/test_box_health_per_condition_identity.sh

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TARGET_SCRIPT="$SCRIPT_DIR/box_health.sh"
[ -r "$TARGET_SCRIPT" ] || { echo "FAIL - cannot read $TARGET_SCRIPT"; exit 1; }

for _fn in problem_set_dedup_key publish_per_condition publish_problems \
           alerted_state_prior alerted_state_lifecycle alerted_state_write \
           clear_destination krepis_push_set_load publish_channel_clear \
           krepis_clear_supported publish_clears publish_console_pages; do
    fn=$(awk -v f="^${_fn}\\\\(\\\\) \\\\{" '$0 ~ f,/^\}/' "$TARGET_SCRIPT")
    if [ -z "$fn" ]; then
        echo "FAIL - ${_fn}() not found in box_health.sh"
        exit 1
    fi
    eval "$fn"
done

TMPDIR_T=$(mktemp -d)
trap 'rm -rf "$TMPDIR_T"' EXIT

THROTTLE_STATE_DIR="$TMPDIR_T"
ALERTED_STATE="$TMPDIR_T/alerted-problems"
INSTANCE_ID="i-test"
UNPUBLISHED_CLEARS=0
CONSOLE_ROUTED_LINES=""
CONSOLE_CLEAR_KEYS=()
CONSOLE_CLEAR_MSGS=()
DEFERRED_PAGE_SEV=(); DEFERRED_PAGE_WIN=(); DEFERRED_PAGE_DKEY=()
DEFERRED_PAGE_MSG=(); DEFERRED_PAGE_COUNT=()
KREPIS_PUSH_SET="critical error"
KREPIS_CLEAR=""
krepis_supports_clear() { return 0; }
# Opening criticals are console-routed since 2026-12-07 (I14071): they reach
# publish_page through publish_console_pages once the console envelope is
# written. This harness stands in for that written-envelope branch.
krepis_supports_console_only() { return 0; }
CONSOLE_ARTIFACT="fleet_check_result:box_health_hygiene"
CONSOLE_PAGE_SEV=(); CONSOLE_PAGE_WIN=(); CONSOLE_PAGE_DKEY=()
CONSOLE_PAGE_MSG=(); CONSOLE_PAGE_COUNT=(); CONSOLE_PAGE_SENDKEY=()

CALLS="$TMPDIR_T/calls"
ALERT_PY="$TMPDIR_T/fake_alert_py"
cat > "$ALERT_PY" <<'FAKE'
#!/bin/bash
a="$*"; printf '%s\n' "${a//$'\n'/ }" >> "$CALLS_FILE"   # one call, one line
exit 0
FAKE
chmod +x "$ALERT_PY"
export CALLS_FILE="$CALLS"

# publish_page is the krepis publish; recorded instead, with the lifecycle
# state the real one would send (derived by the real alerted_state_lifecycle).
PAGES="$TMPDIR_T/pages"
publish_page() {
    printf '%s|%s|%s|%s\n' "$1" "$3" "$(alerted_state_lifecycle "$3")" "$5" >> "$PAGES"
}

PASS=0; FAIL=0
check() {
    if [ "$2" = "$3" ]; then PASS=$((PASS + 1)); echo "  ok   - $1"
    else FAIL=$((FAIL + 1)); echo "  FAIL - $1"; echo "         want: $3"; echo "         got:  $2"; fi
}

# One box_health run's critical tier, from publish to persisted state.
run_tick() {
    : > "$PAGES"; : > "$CALLS"
    DEFERRED_PAGE_SEV=(); DEFERRED_PAGE_WIN=(); DEFERRED_PAGE_DKEY=()
    DEFERRED_PAGE_MSG=(); DEFERRED_PAGE_COUNT=()
    ALERTED_NOW=""
    CONSOLE_PAGE_SEV=(); CONSOLE_PAGE_WIN=(); CONSOLE_PAGE_DKEY=()
    CONSOLE_PAGE_MSG=(); CONSOLE_PAGE_COUNT=(); CONSOLE_PAGE_SENDKEY=()
    publish_per_condition critical 60 "health alert" "$1"
    publish_console_pages
    ALERTED_NOW="${ALERTED_NOW%$'\n'}"
    publish_clears "$(alerted_state_prior)" "$ALERTED_NOW"
    alerted_state_write "$ALERTED_NOW"
}
clears() { grep -c '^-m krepis.alerts clear ' "$CALLS" || true; }
cleared_key() { grep '^-m krepis.alerts clear ' "$CALLS" | sed -n 's/.*--identity-key \([^ ]*\).*/\1/p' | paste -sd, -; }

DISK="disk critical: root >=90% used"
HTTP="service not answering HTTP within 3s: nousergon-console.service"
STALL="memory pressure: nousergon-console.service is stalled on reclaim against its memory cap"
K_DISK="boxhealth-critical-disk_critical:_root_>=90%_used"
K_HTTP="boxhealth-critical-service_not_answering_HTTP_within_3s:_nousergon-console.service"
K_HTTP="${K_HTTP:0:83}"   # 'boxhealth-critical-' (19) + the 64-char cut

echo "1. two conditions together are two pages, each under its single-condition key"
check "the derived key matches the legacy single-condition key" \
    "$(problem_set_dedup_key critical "$DISK")" "$K_DISK"
run_tick "$DISK
$HTTP"
check "two pages" "$(wc -l < "$PAGES" | tr -d ' ')" "2"
check "disk page opens under its own key" "$(grep -c "^critical|$K_DISK|opened|1$" "$PAGES")" "1"
check "HTTP page opens under its own key" "$(grep -c "^critical|$K_HTTP|opened|1$" "$PAGES")" "1"
check "no clear on an empty prior" "$(clears)" "0"

echo "2+3. HTTP ends, disk stands: disk is still_open, only HTTP clears"
run_tick "$DISK"
check "no Telegram page for the standing condition" "$(wc -l < "$PAGES" | tr -d ' ')" "0"
check "disk repeat is routed to the console under the SAME key" "${DEFERRED_PAGE_DKEY[*]}" "$K_DISK"
check "and keeps its severity and window" "${DEFERRED_PAGE_SEV[*]}/${DEFERRED_PAGE_WIN[*]}" "critical/60"
check "exactly one clear" "$(clears)" "1"
check "the clear names the HTTP key, not disk" "$(cleared_key)" "$K_HTTP"

echo "4. a new condition beside a standing one"
run_tick "$DISK
$STALL"
check "disk still_open goes to the console, not Telegram" "$(grep -c "$K_DISK" "$PAGES")/${DEFERRED_PAGE_DKEY[*]}" "0/$K_DISK"
check "stall opened on its own" "$(grep -c "|opened|1$" "$PAGES")" "1"
check "no clear for the standing disk condition" "$(clears)" "0"

echo "5. lines colliding on the 64-char key prefix share one page"
LONG_A="unit xyz: this line is deliberately long enough that its first sixty-four characters A"
LONG_B="unit xyz: this line is deliberately long enough that its first sixty-four characters B"
rm -f "$ALERTED_STATE"
run_tick "$LONG_A
$LONG_B
$DISK"
check "two pages, not three" "$(wc -l < "$PAGES" | tr -d ' ')" "2"
check "the colliding page carries both lines" "$(grep -c '|2$' "$PAGES")" "1"

echo "6. nothing is filtered"
rm -f "$ALERTED_STATE"
run_tick "$DISK
$HTTP
$STALL"
check "every confirmed line reached a page" \
    "$(awk -F'|' '{ n += $4 } END { print n }' "$PAGES")" "3"
check "and is recorded as standing" "$(alerted_state_prior | grep -c .)" "3"
run_tick ""
check "an empty tier publishes nothing" "$(wc -l < "$PAGES" | tr -d ' ')" "0"
check "and clears all three, log-only" "$(clears)" "3"
check "no clear went to Telegram" "$(grep '^-m krepis.alerts clear ' "$CALLS" | grep -vc -- '--no-telegram' || true)" "0"

echo "7. a repeat of a standing condition is never a Telegram send; a new one still is"
rm -f "$ALERTED_STATE"
run_tick "$DISK"
check "first sight opens on Telegram" "$(cat "$PAGES")" "critical|$K_DISK|opened|1"
run_tick "$DISK"
check "second tick sends nothing to Telegram" "$(wc -l < "$PAGES" | tr -d ' ')" "0"
check "but is carried to the console route" "${#DEFERRED_PAGE_DKEY[@]}" "1"
check "and stays recorded as standing" "$(alerted_state_prior | grep -c .)" "1"

echo
echo "PASS=$PASS FAIL=$FAIL"
[ "$FAIL" -eq 0 ]
