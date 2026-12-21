#!/bin/bash
# install-praxis-memory-limits.sh — memory caps for the two Praxis one-shots.
#
# `praxis deploy` renders praxis-beat.service and praxis-deploy.service from the
# operator's host config and sets no memory cap on either. Box memory admission
# refuses a one-shot that has no peak/headroom declaration, and every timer_jobs
# row in budget.yaml must be loaded at exactly its declared caps. This script
# installs those caps as drop-ins. A drop-in leaves the release's unit file
# untouched, and `praxis deploy` relinks only the unit files, never their .d/
# directories.
#
# Routed in deploy-on-merge.sh's ROUTED_INSTALLERS (files mode), ahead of
# install-resource-limits.sh, so the caps are loaded before that installer runs
# its live admission. Idempotent. Must run as root.

set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
SYSTEMD_SRC="$HERE/systemd"
DROPIN_ROOT="/etc/systemd/system"

if [ "$EUID" -ne 0 ]; then
    echo "ERROR: must run as root (sudo)" >&2
    exit 1
fi

for unit in praxis-beat.service praxis-deploy.service; do
    install -d -m 0755 "$DROPIN_ROOT/$unit.d"
    install -m 0644 "$SYSTEMD_SRC/$unit.d/10-memory.conf" "$DROPIN_ROOT/$unit.d/10-memory.conf"
    echo "Installed $DROPIN_ROOT/$unit.d/10-memory.conf"
done

systemctl daemon-reload
