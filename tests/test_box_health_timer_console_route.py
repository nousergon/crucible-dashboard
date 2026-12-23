"""A failing timer or unit reaches the console and the alert bus, not Telegram.

alpha-engine-config-I14071, Brian 2026-12-03: seven `[CRITICAL] box-health`
messages in one evening, each ending "You: nothing." A failing box timer is
fixed by the evening sweep, so it is not his to act on and does not belong in
the operator chat.

What must stay true (the I7857 invariant): the finding is never dropped. It is
on the console envelope, it is still published to the alert bus (so the sweep's
`[Alert fix]` plan lines see it), and if the console envelope cannot be written
it goes to the channel exactly as before.
"""

from __future__ import annotations

import pathlib
import re
import shlex
import tempfile

from tests.box_health_helpers import BOX_HEALTH, run_lifecycle

UNIT = "codex-tick.timer"
LINE = (
    f"timer job failing: {UNIT} (last run result=exit-code, driver=unattributed, "
    "failing run started Thu 2026-12-03 04:01:14 UTC)"
)


def _tmp() -> pathlib.Path:
    return pathlib.Path(tempfile.mkdtemp())


def _tick() -> str:
    return "\n".join([
        (
            f'publish_problems critical "$TIMER_FAILURE_SEND_WINDOW_MIN" "health alert" '
            f'{shlex.quote(LINE)} "boxhealth-critical-timerfail-x" console_page '
            f'"$(timer_failure_send_key "{UNIT}" exit-code unattributed)"'
        ),
        'finalize_alert_lifecycle ""',
    ])


def test_shipped_timer_loop_routes_to_console_page() -> None:
    loop = re.search(r'publish_problems critical "\$TIMER_FAILURE_SEND_WINDOW_MIN".*', BOX_HEALTH)
    assert loop and "console_page" in loop.group(0)


def test_console_written_page_goes_to_bus_without_telegram() -> None:
    run = run_lifecycle(_tick(), _tmp())
    assert run.proc.returncode == 0, run.proc.stderr
    pubs = run.publish_calls
    assert len(pubs) == 1, pubs
    call = pubs[0]
    assert call[call.index("--destination") + 1] == "console_only"
    assert call[call.index("--console-artifact") + 1]
    assert call[call.index("--severity") + 1] == "critical"
    assert "--no-sns" not in call, "the bus/alert-log record must still be written"
    assert any(UNIT in ln for ln in run.console_lines), "the finding must be on the console row"


def test_console_unavailable_falls_back_to_the_channel() -> None:
    run = run_lifecycle(_tick(), _tmp(), {"FAKE_CONSOLE_RC": "3"})
    pubs = run.publish_calls
    assert len(pubs) == 1, pubs
    assert "--destination" not in pubs[0], "fallback must be a normal channel page"
    assert "--alert-class" not in pubs[0], "a send class would let a stored row drop the fallback page"
    assert "falling back to the channel" in run.proc.stderr



def test_other_criticals_open_on_the_bus_not_telegram() -> None:
    """Disk, memory pressure, service down (Brian 2026-12-07): same route."""
    line = "disk critical: root >=90% used"
    body = "\n".join([
        f'publish_per_condition critical 60 "health alert" {shlex.quote(line)}',
        'finalize_alert_lifecycle ""',
    ])
    run = run_lifecycle(body, _tmp())
    assert run.proc.returncode == 0, run.proc.stderr
    (call,) = run.publish_calls
    assert call[call.index("--destination") + 1] == "console_only"
    assert any(line in ln for ln in run.console_lines)


def test_other_criticals_fall_back_to_the_channel() -> None:
    line = "disk critical: root >=90% used"
    body = "\n".join([
        f'publish_per_condition critical 60 "health alert" {shlex.quote(line)}',
        'finalize_alert_lifecycle ""',
    ])
    run = run_lifecycle(body, _tmp(), {"FAKE_CONSOLE_RC": "3"})
    (call,) = run.publish_calls
    assert "--destination" not in call
