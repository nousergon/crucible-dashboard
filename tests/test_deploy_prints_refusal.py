"""A refused deploy prints the checker's refusal lines (alpha-engine-config-I15077).

deploy.yml only shows the SSM command's stdout; the checkers write to the box's
deploy log. fail() must echo this run's refusal lines, and nothing else from
that log.
"""
import re
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "infrastructure" / "deploy-on-merge.sh"


def _harness(log: Path) -> str:
    text = SCRIPT.read_text()
    start = text.index("log() {")
    end = text.index("\n}\n", text.index("fail() {")) + 3
    return f'LOG="{log}"\n' + text[start:end]


def _run(tmp_path: Path, before: str, during: str) -> str:
    log = tmp_path / "deploy.log"
    log.write_text(before)
    body = _harness(log) + f"cat >> \"$LOG\" <<'X'\n{during}X\nfail \"install-resource-limits.sh\"\n"
    out = subprocess.run(["bash", "-c", body], capture_output=True, text=True)
    assert out.returncode == 1
    return out.stdout


def test_this_runs_refusals_are_printed(tmp_path: Path) -> None:
    stdout = _run(
        tmp_path,
        before="memory admission refused: from an earlier run\n",
        during="pip noise https://example.invalid/token\n"
        "memory admission refused: llm-calls-day.service: one-shot has no declaration\n"
        "REFUSING to install: live memory admission failed.\n",
    )
    assert "FAIL install-resource-limits.sh" in stdout
    assert "memory admission refused: llm-calls-day.service" in stdout
    assert "REFUSING to install" in stdout
    assert "earlier run" not in stdout
    assert "pip noise" not in stdout


def test_no_refusal_lines_means_no_extra_block(tmp_path: Path) -> None:
    stdout = _run(tmp_path, before="", during="some other failure\n")
    assert "refusal reasons" not in stdout
    assert re.search(r"FAIL install-resource-limits.sh", stdout)
