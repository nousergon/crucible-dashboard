"""box_hygiene.sh prunes only producer-labelled disposable images, and a failed prune fails the unit.

2026-12-18: the root disk reached 98% with 263 unused images. Review 6418332069: an unlabelled
image (Quadlet Pull=never, a rollback digest) must never be pruned, and a failed prune must
reach the failed-unit watchdog instead of logging zero.
"""
import pathlib
import subprocess

SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "infrastructure" / "box_hygiene.sh"


def _run_block(tmp_path: pathlib.Path, podman_rc: int) -> tuple[str, str]:
    text = SCRIPT.read_text()
    block = text[text.index("DISPOSABLE_IMAGE_LABEL="):]
    block = block[:block.index("\nfi\n") + 4]
    calls = tmp_path / "calls"
    shell = f"""
log() {{ echo "LOG $*"; }}
podman() {{ echo "$*" >> {calls}; echo "deleted-id"; return {podman_rc}; }}
""" + block + '\necho "failed=$hygiene_failed"\n'
    out = subprocess.run(["bash", "-c", shell], capture_output=True, text=True, check=True).stdout
    return calls.read_text(), out


def test_prune_is_limited_to_labelled_disposable_images(tmp_path):
    calls, out = _run_block(tmp_path, 0)
    assert calls.strip() == "image prune -a -f --filter label=nousergon.disposable=true --filter until=24h"
    assert "pruned: 1" in out and "failed=0" in out


def test_failed_prune_fails_the_hygiene_unit(tmp_path):
    _, out = _run_block(tmp_path, 125)
    assert "FAIL disposable image prune" in out and "failed=1" in out
