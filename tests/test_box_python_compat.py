"""Box scripts run under the host's system python3, which is older than 3.10.

`zip(..., strict=True)` in systemd_memory.py raised TypeError there and made
install-resource-limits.sh refuse every dashboard deploy from 2026-11-29
(alpha-engine-config-I14284). Keep 3.10+-only call forms out of infrastructure/.
"""
import ast
from pathlib import Path

INFRA = Path(__file__).resolve().parents[1] / "infrastructure"


def test_no_zip_strict_in_box_scripts() -> None:
    offenders = []
    for path in sorted(INFRA.rglob("*.py")):
        tree = ast.parse(path.read_text(), filename=str(path))
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                    and node.func.id == "zip"
                    and any(k.arg == "strict" for k in node.keywords)):
                offenders.append(f"{path.relative_to(INFRA.parent)}:{node.lineno}")
    assert not offenders, f"zip(strict=...) needs Python 3.10+: {offenders}"
