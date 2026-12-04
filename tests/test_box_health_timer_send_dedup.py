"""A flapping timer finding is SENT once per 24h, not once per flap.

alpha-engine-config-I14071. The episode key ends when the unit next succeeds, so
a timer that fails, succeeds and fails again opened a fresh episode, with a new
dedup key and a new Telegram message, each time. Measured from the alert log on
2026-12-02: 22 box-health opens in one day, 17 of them timer findings
(emit-service-memory.timer, gha-offload-console-feeds.timer, ...).

The identity key (lifecycle, clears) is unchanged. What changes is the key krepis
dedups on: it carries unit, Result and driver and no run or episode.
"""

from __future__ import annotations

import pathlib
import shlex
import tempfile

from tests.box_health_helpers import run_lifecycle

UNIT = "emit-service-memory.timer"


def _tmp() -> pathlib.Path:
    return pathlib.Path(tempfile.mkdtemp())


def _page(result: str, driver: str, ts: str) -> str:
    line = f"timer job failing: {UNIT} (last run result={result}, driver={driver})"
    return "\n".join([
        f'_key=$(timer_failure_episode_key "{UNIT}" "{result}" "{driver}" "{ts}" '
        '"$(alerted_state_prior | cut -f1)")',
        'publish_problems critical "$TIMER_FAILURE_SEND_WINDOW_MIN" "health alert" '
        f'{shlex.quote(line)} "$_key" channel '
        f'"$(timer_failure_send_key "{UNIT}" "{result}" "{driver}")"',
    ])


def _dedup(run) -> list[tuple[str, str, str]]:
    out = []
    for c in run.publish_calls:
        out.append((
            c[c.index("--dedup-key") + 1],
            c[c.index("--dedup-window-min") + 1],
            c[c.index("--identity-key") + 1],
        ))
    return out


def test_two_episodes_of_one_unit_share_one_send_key_and_a_24h_window():
    body = "\n".join([
        _page("exit-code", "unattributed", "Wed 2026-12-02 10:00:00 UTC"),
        'ALERTED_NOW=""',  # unit recovered: episode over, state emptied
        _page("exit-code", "unattributed", "Wed 2026-12-02 14:00:00 UTC"),
    ])
    calls = _dedup(run_lifecycle(body, _tmp()))
    assert len(calls) == 2
    (k1, w1, i1), (k2, w2, i2) = calls
    assert k1 == k2, "a re-opened flap must reuse the send key so krepis dedups it"
    assert i1 != i2, "each episode keeps its own identity for the lifecycle/clear"
    assert w1 == w2 == "1440"


def test_a_different_driver_or_unit_or_result_has_a_different_send_key():
    body = "\n".join([
        _page("exit-code", "unattributed", "Wed 2026-12-02 10:00:00 UTC"),
        _page("exit-code", "access-denied", "Wed 2026-12-02 10:05:00 UTC"),
        _page("timeout", "unattributed", "Wed 2026-12-02 10:10:00 UTC"),
    ])
    keys = [k for k, _, _ in _dedup(run_lifecycle(body, _tmp()))]
    assert len(set(keys)) == 3


def test_send_key_names_unit_result_and_driver_only():
    body = _page("exit-code", "unattributed", "Wed 2026-12-02 10:00:00 UTC")
    (key, _, _), = _dedup(run_lifecycle(body, _tmp()))
    assert key == (
        "boxhealth-critical-timerfail-send-emit-service-memory.timer-exit-code-unattributed"
    )
