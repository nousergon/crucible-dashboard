"""Owner-rendered one-shots get their cap from budget.yaml, not a hand-kept copy.

`praxis deploy` renders praxis-beat.service and praxis-deploy.service with no
memory cap. A hand-written drop-in per unit repeated each cap in a second file
and needed its own installer. `render: true` on a timer_jobs row makes
install-resource-limits.sh write the drop-in from the row itself.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).parent.parent
INSTALLER = REPO_ROOT / "infrastructure" / "install-resource-limits.sh"
BUDGET = REPO_ROOT / "infrastructure" / "systemd" / "resource-limits" / "budget.yaml"


def test_installer_renders_only_render_true_timer_rows_at_their_declared_caps(tmp_path):
    spec = yaml.safe_load(BUDGET.read_text())
    spec["services"] = [{"unit": "app.service", "memory_high": "80M", "memory_max": "100M"}]
    spec["timer_jobs"] = [
        {"unit": "owned.service", "render": True, "memory_high": "70M", "memory_max": "90M"},
        {"unit": "selfcapped.service", "memory_high": "60M", "memory_max": "80M"},
    ]
    fixture = tmp_path / "budget.yaml"
    fixture.write_text(yaml.safe_dump(spec))
    env = dict(os.environ, BUDGET=str(fixture), RUNTIME_DROPIN_ROOT=str(tmp_path))
    out = subprocess.run(["bash", str(INSTALLER), "--dry-run"],
                         capture_output=True, text=True, env=env, check=True).stdout
    writes = dict(re.findall(r"would write /etc/systemd/system/([^/]+)\.d/99-resource-limits\.conf \((.*)\)", out))
    assert set(writes) == {"app.service", "owned.service"}
    assert writes["owned.service"] == "MemoryHigh=70M MemoryMax=90M"



def test_a_non_boolean_render_key_is_refused_not_read_as_unrendered(tmp_path):
    spec = yaml.safe_load(BUDGET.read_text())
    next(j for j in spec["timer_jobs"] if j.get("render"))["render"] = "yes"
    fixture = tmp_path / "budget.yaml"
    fixture.write_text(yaml.safe_dump(spec))
    done = subprocess.run(
        ["python3", str(REPO_ROOT / "infrastructure" / "check_memory_budget.py"),
         "--declared", "--quiet", "--budget", str(fixture)],
        capture_output=True, text=True, check=False)
    assert done.returncode == 1
    assert "render must be true or false" in done.stdout + done.stderr
