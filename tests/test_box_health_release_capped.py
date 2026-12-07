"""box_health.sh monitors budget.yaml::release_capped units for liveness.

WHY (alpha-engine-config-I14909, 2026-12-07). Gen's four native units
(ne-native-router, ne-native-proxy, ne-native-egress-bridge, nous-ergon-gen)
joined budget.yaml as `release_capped:` (crucible-dashboard#1056), but the
manifest carried only `services:` and `manifest_exclude:`, so the watchdog
reported them as "unmonitored enabled service(s)" on every run and never
checked whether they were up. They are now monitored, not excluded.

Their unit files carry no [Install] section and only their release gate
(nous-ergon-ops activate_gen.py) starts or stops them, so `inactive` with a
static unit file is the gate's intended state while Gen is inactive. A
`failed` unit is always an outage; a stopped one only when it is enabled.
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest
import yaml

from tests.box_health_helpers import classify, run_pure

REPO_ROOT = Path(__file__).parent.parent
GENERATOR = REPO_ROOT / "infrastructure" / "generate-box-manifest.py"
BOX_HEALTH = (REPO_ROOT / "infrastructure" / "box_health.sh").read_text()
BUDGET = yaml.safe_load(
    (REPO_ROOT / "infrastructure" / "systemd" / "resource-limits" / "budget.yaml").read_text()
)


def manifest() -> str:
    return subprocess.run(["python3", str(GENERATOR), "--stdout"], capture_output=True,
                          text=True, check=True).stdout


def test_manifest_lists_every_release_capped_unit_and_excludes_none() -> None:
    out = manifest()
    listed = re.search(r"^RELEASE_CAPPED=\((.*)\)$", out, re.M)
    assert listed, "manifest must carry RELEASE_CAPPED"
    expected = [row["unit"] for row in BUDGET.get("release_capped") or []]
    assert expected, "budget.yaml declares Gen's release-capped units"
    assert listed.group(1).split() == expected
    excluded = re.search(r"^MONITOR_EXCLUDE=\((.*)\)$", out, re.M)
    assert excluded and not set(expected) & set(excluded.group(1).split())


def test_release_capped_units_count_as_covered_for_the_unmonitored_scan() -> None:
    assert ('unmonitored_enabled_services /etc/systemd/system "${SERVICES[*]} ${RELEASE_CAPPED[*]}'
            in BOX_HEALTH)
    assert 'for s in "${RELEASE_CAPPED[@]}"; do' in BOX_HEALTH
    # Declared before the manifest is sourced, so an older manifest leaves it empty under set -u.
    assert BOX_HEALTH.index("RELEASE_CAPPED=()") < BOX_HEALTH.index('. "$MANIFEST"')


@pytest.mark.parametrize("active,file_state,expected", [
    ("active", "static", ""),
    ("activating", "static", ""),
    ("inactive", "static", ""),        # the release gate keeps Gen stopped: not an outage
    ("inactive", "disabled", ""),
    ("failed", "static", "service down: nous-ergon-gen.service (failed; release-capped)"),
    ("failed", "enabled", "service down: nous-ergon-gen.service (failed; release-capped)"),
    ("inactive", "enabled",
     "service down: nous-ergon-gen.service (enabled but inactive; release-capped)"),
])
def test_liveness_verdict(active: str, file_state: str, expected: str) -> None:
    assert run_pure("release_capped_problem", "nous-ergon-gen.service", active, file_state) == expected


def test_a_down_release_capped_unit_classifies_like_any_service_outage() -> None:
    assert (classify("service down: nous-ergon-gen.service (failed; release-capped)")
            == classify("service down: nous-ergon-gen.service"))
