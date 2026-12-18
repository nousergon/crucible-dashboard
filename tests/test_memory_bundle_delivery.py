"""Checker delivery must not depend on admitting an application restart."""
import os
from pathlib import Path
import shutil
import subprocess

import pytest

INFRA = Path(__file__).resolve().parents[1] / "infrastructure"

@pytest.mark.parametrize("missing", [False, True])
def test_bundle_only_never_mutates_services(tmp_path, missing):
    source = tmp_path / "source"
    shutil.copytree(INFRA, source)
    if missing:
        (source / "batch_memory.py").unlink()
    bundle = tmp_path / "bundle"
    publisher = tmp_path / "installed-publisher"
    publisher.write_text("previous publisher")

    sentinel = tmp_path / "service-mutation"
    script = (source / "install-box-health.sh").read_text()
    previous = script
    script = script.replace('if [ "$EUID" -ne 0 ]; then', 'if false; then')
    assert script != previous, "installer test path substitution did not apply"
    previous = script
    script = script.replace('REPO_INFRA="/home/ec2-user/alpha-engine-dashboard/infrastructure"', f'REPO_INFRA="{source}"')
    assert script != previous, "installer test path substitution did not apply"
    previous = script
    script = script.replace('MEMORY_BUNDLE_ROOT="/usr/local/lib/box-health-memory"', f'MEMORY_BUNDLE_ROOT="{bundle}"')
    assert script != previous, "installer test path substitution did not apply"
    script = script.replace('MEMORY_PUBLISHER="/usr/local/bin/emit_service_memory.sh"',
                            f'MEMORY_PUBLISHER="{publisher}"')
    # Fail safely at the first non-bundle install; no host paths are touched.
    previous = script
    script = script.replace('install -m 0644 "$REPO_INFRA/workload_pauses.py" /usr/local/bin/workload_pauses.py', f'touch "{sentinel}"; exit 91')
    assert script != previous, "installer test path substitution did not apply"
    runner = tmp_path / "run.sh"
    runner.write_text(script)
    result = subprocess.run(["bash", str(runner), "--memory-bundle-only"], capture_output=True, text=True, env=os.environ.copy())
    assert not sentinel.exists()
    if missing:
        assert publisher.read_text() == "previous publisher"
    else:
        assert publisher.read_bytes() == (source / "emit_service_memory.sh").read_bytes(), result.stderr
    if missing:
        assert result.returncode != 0
        assert not (bundle / "current").exists()
        assert not list(bundle.glob("budget.*"))
    else:
        assert result.returncode == 0, result.stderr
        assert (bundle / "current" / "batch_memory.py").read_bytes() == (INFRA / "batch_memory.py").read_bytes()

def test_bundle_delivery_precedes_unchanged_application_gate():
    script = (INFRA / "deploy-on-merge.sh").read_text()
    delivery = script.index('install-box-health.sh" --memory-bundle-only')
    gate = script.index('gate_applications "${DEPLOY_APPLICATIONS[@]}"')
    assert delivery < gate
    assert '|| fail "memory checker bundle publication"' in script[delivery:gate]


def _run_gate(active: str, maintain_ok: bool, admit_ok: bool) -> subprocess.CompletedProcess[str]:
    script = (INFRA / "deploy-on-merge.sh").read_text()
    helper = script[script.index("gate_applications() {"):]
    helper = helper[:helper.index("\n}") + 2]
    shell = f"""
LOG=/dev/stdout
REPO_DIR=/fixture
MEMORY_PY=fake_py
log() {{ :; }}
fail() {{ echo "FAIL: $*"; exit 1; }}
systemctl() {{ [ "$3" = {active} ]; }}
fake_py() {{
    case "$2" in
        --maintain-active) echo "maintain ${{*:3}}"; {str(maintain_ok).lower()} ;;
        --preflight) echo "admit"; {str(admit_ok).lower()} ;;
    esac
}}
"""
    return subprocess.run(["bash", "-c", shell + helper + "\ngate_applications old.service new.service\necho deployed\n"],
                          capture_output=True, text=True)


def test_first_activation_goes_through_capacity_admission_not_maintenance():
    """Review 6417610066: an inactive application in the deploy set was sent to
    maintenance, refused, and never reached capacity admission."""
    admitted = _run_gate("old.service", maintain_ok=True, admit_ok=True)
    assert admitted.stdout.splitlines() == ["maintain old.service", "admit", "deployed"]
    refused = _run_gate("old.service", maintain_ok=True, admit_ok=False)
    assert refused.returncode == 1 and "FAIL: capacity admission refused first activation of new.service" in refused.stdout
    drifted = _run_gate("old.service", maintain_ok=False, admit_ok=True)
    assert drifted.returncode == 1 and "maintenance would activate" in drifted.stdout
