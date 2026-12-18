"""box_hygiene.sh prunes only unused images older than a day (2026-12-18 disk at 98%)."""
import pathlib
import subprocess

SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "infrastructure" / "box_hygiene.sh"


def test_image_prune_keeps_recent_and_in_use_images_for_every_user(tmp_path):
    text = SCRIPT.read_text()
    block = text[text.index("if command -v podman"):]
    block = block[:block.index("\nfi\n") + 4]
    calls = tmp_path / "calls"
    shell = f"""
log() {{ :; }}
podman() {{ echo "root $*" >> {calls}; }}
runuser() {{ shift 3; echo "$USER_ARG $*" >> {calls}; }}
cache_users() {{ printf 'root\\t/root\\nec2-user\\t/home/ec2-user\\n'; }}
getent() {{ :; }}
"""
    subprocess.run(["bash", "-c", shell + block], check=True)
    lines = calls.read_text().splitlines()
    assert len(lines) == 2
    assert all("image prune -a -f --filter until=24h" in line for line in lines)
