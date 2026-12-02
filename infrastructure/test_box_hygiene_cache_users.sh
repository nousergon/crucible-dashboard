#!/bin/bash
# test_box_hygiene_cache_users.sh — regression test for cache_users() and
# clear_user_caches() in box_hygiene.sh (alpha-engine-config-I14928).
#
# The bug it guards: box_hygiene.sh cleared package caches for ec2-user only.
# Measured on the dashboard box 2026-11-30, root's pip cache was 1.3 GB and
# node-gyp/bun caches another ~280 MB, regrowing after every deploy, while the
# 32 GB root sat at 88-98% for two weeks. The pass now covers root and every
# login account, and node-gyp is one of its cache classes.
#
# Both functions are extracted and exercised without a box: cache_users() is a
# pure function of `getent passwd`-shaped stdin; clear_user_caches() is run
# for the `root` branch against a temporary home (no runuser, no privilege).
#
# Run directly, or via tests/test_dash_deploy_infra.py under pytest:
#   bash infrastructure/test_box_hygiene_cache_users.sh

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TARGET_SCRIPT="$SCRIPT_DIR/box_hygiene.sh"

log() { echo "box_hygiene: $*"; }
for fn_name in cache_users clear_user_caches; do
    fn=$(awk "/^${fn_name}\\(\\) \\{/,/^\\}/" "$TARGET_SCRIPT")
    if [ -z "$fn" ]; then
        echo "FAIL - ${fn_name}() not found in box_hygiene.sh"
        exit 1
    fi
    eval "$fn"
done
dirs_line=$(grep -E '^USER_CACHE_DIRS=\(' "$TARGET_SCRIPT")
[ -n "$dirs_line" ] || { echo "FAIL - USER_CACHE_DIRS not found in box_hygiene.sh"; exit 1; }
eval "$dirs_line"

PASS=0
FAIL=0
check() {
    local desc="$1" got="$2" want="$3"
    if [ "$got" = "$want" ]; then
        PASS=$((PASS + 1)); echo "  ok   $desc"
    else
        FAIL=$((FAIL + 1)); echo "  FAIL $desc — expected '$want', got '$got'"
    fi
}

echo "cache_users() — root and login accounts only:"
got=$(cache_users <<'PASSWD' | tr '\t' ' ' | paste -sd, -
root:x:0:0:root:/root:/bin/bash
bin:x:1:1:bin:/bin:/sbin/nologin
codex-review:x:992:990::/var/lib/codex-review:/sbin/nologin
ec2-user:x:1000:1000:EC2 Default User:/home/ec2-user:/bin/bash
metron:x:1001:1001::/home/metron:/bin/bash
nfsnobody:x:65534:65534:Anonymous NFS User:/var/lib/nfs:/sbin/nologin
odd:x:1002:1002::/:/bin/bash
relative:x:1003:1003::home/rel:/bin/bash
PASSWD
)
check "root, ec2-user and metron; no system, nobody, / or relative homes" "$got" \
    "root /root,ec2-user /home/ec2-user,metron /home/metron"

echo "USER_CACHE_DIRS — the measured classes are all covered:"
for want in .cache/pip .cache/uv .cache/node-gyp .bun/install/cache .npm/_cacache; do
    found=no
    for d in "${USER_CACHE_DIRS[@]}"; do [ "$d" = "$want" ] && found=yes; done
    check "$want is a cache class" "$found" yes
done

echo "clear_user_caches() — clears the classes, keeps everything else:"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
home="$tmp/home"
mkdir -p "$home/.cache/pip/http" "$home/.cache/node-gyp/22.1.0" "$home/.bun/install/cache/x" \
         "$home/.cache/keep" "$home/app/.venv" "$tmp/outside"
head -c 4096 /dev/zero > "$home/.cache/pip/http/blob"
echo keep > "$home/.cache/keep/file"
echo venv > "$home/app/.venv/file"
echo outside > "$tmp/outside/file"
mkdir -p "$home/.npm"
ln -s "$tmp/outside" "$home/.npm/_cacache"
out=$(clear_user_caches root "$home")
check "pip cache removed" "$([ -e "$home/.cache/pip" ] && echo present || echo gone)" gone
check "node-gyp cache removed" "$([ -e "$home/.cache/node-gyp" ] && echo present || echo gone)" gone
check "bun cache removed" "$([ -e "$home/.bun/install/cache" ] && echo present || echo gone)" gone
check "an unlisted cache dir is kept" "$(cat "$home/.cache/keep/file")" keep
check "a venv is kept" "$(cat "$home/app/.venv/file")" venv
check "a symlinked cache class is not followed" "$(cat "$tmp/outside/file")" outside
check "the symlink itself is left in place" "$([ -L "$home/.npm/_cacache" ] && echo link || echo none)" link
case "$out" in
    "box_hygiene: caches cleared for root ($home): "*MB) check "one journal line per user" yes yes ;;
    *) check "one journal line per user" "$out" "box_hygiene: caches cleared for root ($home): <n>MB" ;;
esac
check "a missing home is a no-op" "$(clear_user_caches root "$tmp/nope"; echo rc=$?)" "rc=0"

echo
echo "$PASS passed, $FAIL failed"
[ "$FAIL" -eq 0 ]
