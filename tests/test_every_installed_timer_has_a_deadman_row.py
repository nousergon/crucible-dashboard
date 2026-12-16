"""Every timer this repo installs must declare a dead-man threshold.

WHY
---
`box_health.sh` classifies a timer with no `timers:` row in `budget.yaml` as::

    notice: timer has no dead-man threshold: <name> - add a timers: row to budget.yaml

That finding has now been raised, fixed by hand, and raised again for a
DIFFERENT timer at least four times:

  * 2026-07-29  `metron-intraday.timer`   installed with no row - and because the
                                          no-budget branch returned early, the
                                          watchdog reported the missing row while
                                          the job was failing 48 of 48 runs.
  * 2026-08-08  three dashboard-box timers at once (alpha-engine-config-I6657).
  * 2026-08-20  `emit-service-memory.timer`, installed by
                `install-cloudwatch-agent-config.sh` the same day the T1-8
                working-set series it feeds was adopted into policy.

Each instance was closed by adding the row. None of them closed the CLASS,
because nothing structurally links "an installer enables a timer" to "budget.yaml
declares how long that timer may go quiet". The registration is hand-maintained,
so the next timer re-opens the finding, and the operator sees the same notice
again with a new name in it.

`shared-application-host-policy.md` T1-6 already states the rule this test
enforces - the watchdog's coverage "must be derived from the installed units,
not hand-listed". The service half of `budget.yaml` has a live coverage
self-check on the box (`watchdog: unmonitored enabled service(s)`); the timer
half had only an advisory notice, which is a report, not an enforcement.

This test moves the finding from the box's notice stream to CI, where it blocks
the PR that would have introduced it. A timer arrives with its threshold or it
does not arrive.

Source-text assertions, matching `test_box_health_budget_wiring.py`: the
installers run as root on an EC2 box and executing them in CI is not
meaningful. What is pinned here is the CONTRACT between two files in this repo.

SCOPE, stated because it bounds the guarantee: this covers timers whose unit
file or `systemctl enable` lives in THIS repo. Timers installed onto the shared
box by metron, nous-ergon-ops or the-cyphering cannot be checked from here.

THAT SCOPE IS NO LONGER THE END OF THE STORY (alpha-engine-config-I8034). It
held right up until 2026-08-21, when nous-ergon-ops-PR809 armed
`litellm-config-reconcile.timer` and `llm-capability-probe.timer` and the box
raised the finding for the fifth and sixth time, hours later, exactly as this
docstring predicted it would. A guard that correctly documents the case it
cannot catch is still a guard that does not catch it.

The structural half now lives in the unit file: a timer may declare
`X-DeadManStaleness=` under its own `[Unit]` section, and
`generate-box-manifest.py` merges those with `budget.yaml::timers` when it
renders `TIMER_MAX_STALENESS`. So a foreign repo's timer carries its own
threshold instead of requiring a second edit here, and each installer repo can
enforce the key against its OWN unit files - a check each of them CAN run.
`nous-ergon-ops/tests/test_every_timer_declares_a_deadman.py` is the first.

This test is unchanged and stays: budget.yaml is still the curated surface, it
still wins a disagreement, and a timer THIS repo installs still takes a row
here rather than relying on the key.

EXCEPT FOR ONE LINE, which is why the paragraph above says "stays" rather than
"is untouched". Adopting the key in the generator while this guard still
demanded a row made the two halves of one contract disagree: the box covered a
timer that CI reported as uncovered, and the only way to satisfy both was again
the second hand-maintained edit the key retires. So the unit-file check now
accepts EITHER registration, and `TestTheUnitKeyHalfOfTheContract` pins the key
literal against the generator's, exercises the accepted and rejected branches
over scratch trees, and refuses an empty value -- which the generator's
parse_duration would refuse at install time. The installer-enabled check is
deliberately NOT loosened: a `systemctl enable` line here is this repo's
decision to run a timer, and a key inside a foreign unit file is not a
substitute for stating its threshold in `budget.yaml`.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
INFRA = REPO / "infrastructure"
BUDGET = INFRA / "systemd" / "resource-limits" / "budget.yaml"

# `- unit: foo.timer` under the `timers:` block. The service block uses the same
# key, so the `.timer` suffix is what selects timer rows - and it is also what
# makes a row for a *.service impossible to mistake for one.
_DECLARED_RE = re.compile(r"^\s*-\s*unit:\s*(\S+\.timer)\s*$", re.MULTILINE)

# `systemctl enable foo.timer` / `systemctl enable --now foo.timer`, with an
# optional sudo and optional leading whitespace or `if `.
_ENABLE_RE = re.compile(r"systemctl\s+enable(?:\s+--now)?\s+(\S+\.timer)")


#: The `[Unit]` key a timer uses to carry its own dead-man threshold
#: (alpha-engine-config-I8034). Same literal as generate-box-manifest.py's
#: DEADMAN_KEY; pinned against that module in
#: TestTheUnitKeyHalfOfTheContract below so the two cannot drift.
DEADMAN_KEY = "X-DeadManStaleness"


def _declared_timers() -> set[str]:
    return set(_DECLARED_RE.findall(BUDGET.read_text()))


def _timer_unit_files() -> set[str]:
    return {p.name for p in INFRA.rglob("*.timer")}


def _unit_declared_timers() -> set[str]:
    """Timers whose own unit file declares `X-DeadManStaleness=`.

    The second registration path, and the reason a budget.yaml row is no
    longer the only way to satisfy the unit-file check: the generator merges
    this key into `TIMER_MAX_STALENESS` at install time, so a timer carrying it
    IS covered on the box. Only files this repo actually ships are read;
    `/etc/systemd/system` is the box, not this tree, and reading it here would
    make the result depend on the machine running CI.
    """
    found: set[str] = set()
    for path in INFRA.rglob("*.timer"):
        for line in path.read_text(errors="ignore").splitlines():
            key, _, raw = line.strip().partition("=")
            if key.strip() == DEADMAN_KEY and raw.strip():
                found.add(path.name)
                break
    return found


def _installer_enabled_timers() -> set[str]:
    found: set[str] = set()
    for sh in INFRA.rglob("*.sh"):
        # Comments stripped BEFORE matching. A shell comment is not an execution
        # path, and matching one is the bug class that put a scheduled-identity
        # scan on a YAML comment on 2026-08-27 — a file's own rationale tripping
        # the guard that rationale explains, with the only available "fix" being
        # to delete the explanation. Hit live 2026-08-28: box_health.sh's note on
        # WHY a timer must not carry `Requires=` used a literal
        # `systemctl enable --now <name>.timer` as its example and was harvested
        # here as an installer (alpha-engine-config-I9062).
        # FULL-LINE comments only, deliberately. Truncating at the first `#`
        # anywhere would also cut a real command that follows a `#` inside a
        # quoted string, turning a false positive into a false NEGATIVE — the
        # worse direction for a guard.
        stripped = "\n".join(
            ln for ln in sh.read_text().splitlines() if not ln.lstrip().startswith("#")
        )
        found.update(_ENABLE_RE.findall(stripped))
    return found


def _this_module():
    """This module object, so a test can point INFRA at a scratch tree.

    The helpers read the module-level INFRA at call time rather than binding it
    as a default argument, and that is deliberate: it is what lets a test run
    the SHIPPED harvester over a synthetic tree instead of asserting a regex
    second-hand. Going through sys.modules keeps the re-binding visible as a
    test concern rather than a global the production helpers know about.
    """
    import sys

    return sys.modules[__name__]


def _fail_message(missing: set[str], how: str) -> str:
    names = ", ".join(sorted(missing))
    return (
        f"{how} but has no dead-man threshold in budget.yaml: {names}.\n"
        f"Add a `- unit: <name>` row with `max_staleness:` and a `note:` under "
        f"`timers:` in {BUDGET.relative_to(REPO)}.\n"
        "Without it, box_health.sh can still see the timer stop firing and still "
        "see it fail, but CANNOT see it fire on a mis-edited OnCalendar - and it "
        "raises a `notice:` on the box on every run until the row exists."
    )


def test_every_timer_unit_file_in_this_repo_is_declared():
    """A unit file shipped here is a timer we intend to run. It needs a budget.

    A row in budget.yaml OR the unit's own `X-DeadManStaleness=` key, because
    the manifest merges both sources and budget.yaml wins a disagreement
    (alpha-engine-config-I8034). Until this accepted the key, the two halves of
    that feature disagreed: `generate-box-manifest.py` adopted an installed
    timer's own threshold, so the box carried a dead-man for it and never
    raised `notice: timer has no dead-man threshold` -- while this guard, the
    CI half of the same contract, still required a row the box does not need.
    The observable effect was exactly the class the module docstring tracks: a
    timer shipped here with its threshold declared on the unit was reported as
    uncovered by CI and covered on the box, and the only way to satisfy both
    was the second hand-maintained edit this whole design exists to retire.
    """
    covered = _declared_timers() | _unit_declared_timers()
    missing = _timer_unit_files() - covered
    assert not missing, _fail_message(
        missing, "This repo ships a timer unit file with no budget.yaml row and "
                 f"no {DEADMAN_KEY}= key"
    )


def test_every_timer_an_installer_enables_is_declared():
    """Covers timers enabled here whose unit file is written by another repo.

    `boot-pull.sh` enabling `metron-intraday.timer` is the live example: the
    unit comes from metron, the decision to run it on this box is made here, so
    the declaration obligation is here too.
    """
    missing = _installer_enabled_timers() - _declared_timers()
    assert not missing, _fail_message(missing, "An installer in this repo enables a timer")


def test_the_notice_string_box_health_emits_still_names_this_file():
    """If the notice's wording drifts, this test's docstring stops being true.

    Pinned because the whole argument above rests on the on-box finding and the
    CI guard describing the SAME contract. A rename that touched only one of
    them would leave an operator reading a notice that points at a file with no
    guard, or a guard enforcing a rule nothing reports.
    """
    box_health = (INFRA / "box_health.sh").read_text()
    assert "add a timers: row to budget.yaml" in box_health, (
        "box_health.sh no longer emits the dead-man registration notice this "
        "test mirrors. Re-derive the contract before changing either side."
    )


def test_a_commented_out_enable_is_not_harvested_as_an_installer(tmp_path, monkeypatch):
    """A shell comment is not an execution path.

    Hit live 2026-08-28 (alpha-engine-config-I9062): `box_health.sh`'s note
    explaining WHY a timer must not carry `Requires=<x>.service` used a literal
    `systemctl enable --now <name>.timer` as its example, and this harvester read
    the prose as an installer — so the file's own rationale tripped the guard
    that rationale explains, and the only available "fix" was to delete the
    explanation. Same bug class as the 2026-08-27 scheduled-identity scan that
    matched `ne-admin` inside a YAML comment.

    Executed against the real harvester over a real file, not asserted from the
    regex: what shipped is the comment-stripping in `_installer_enabled_timers`,
    and a test of a re-implementation would prove only that two copies agree.
    """
    scratch = tmp_path / "infrastructure"
    scratch.mkdir()
    (scratch / "install-fake.sh").write_text(
        "#!/bin/bash\n"
        "# systemctl enable --now commented-out.timer\n"
        "   # systemctl enable --now indented-comment.timer\n"
        "systemctl enable --now really-enabled.timer\n"
    )
    monkeypatch.setattr(_this_module(), "INFRA", scratch)
    found = _installer_enabled_timers()

    assert "really-enabled.timer" in found
    assert "commented-out.timer" not in found
    assert "indented-comment.timer" not in found


class TestTheUnitKeyHalfOfTheContract:
    """`X-DeadManStaleness=` is a registration path, so it must satisfy this guard.

    The generator adopts the key; a guard that did not would demand the second
    hand-maintained edit the key exists to retire, and would report a timer as
    uncovered that the box covers. These execute the real helpers over scratch
    trees, so the accepted AND the rejected branch are both exercised -- a guard
    that accepts a key-shaped comment, or an empty value, would be worse than
    the row it replaced, because the box would run with no threshold at all.
    """

    def test_the_key_matches_the_generators(self):
        """Two literals in two files, pinned together.

        A rename on one side would silently un-cover every timer that relies on
        the key: the generator would stop merging it and the guard would keep
        accepting it, so CI stays green while the box's `TIMER_MAX_STALENESS`
        loses the entry.
        """
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "genmanifest", INFRA / "generate-box-manifest.py"
        )
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        assert mod.DEADMAN_KEY == DEADMAN_KEY

    def test_a_timer_declaring_the_key_is_covered(self, tmp_path, monkeypatch):
        scratch = tmp_path / "infrastructure"
        scratch.mkdir()
        (scratch / "declared.timer").write_text(
            "[Unit]\n"
            f"{DEADMAN_KEY}=26h\n"
            "\n[Timer]\nOnCalendar=daily\n"
        )
        (scratch / "undeclared.timer").write_text("[Timer]\nOnCalendar=daily\n")

        monkeypatch.setattr(_this_module(), "INFRA", scratch)
        # `_declared_timers()` reads budget.yaml through the module-level BUDGET
        # constant, NOT through INFRA, so the scratch tree does not hide the
        # real repo's rows. Stubbed to the empty set so the assertion below
        # tests the key's coverage and not this repo's budget contents -- a row
        # added later must not silently satisfy it.
        monkeypatch.setattr(_this_module(), "_declared_timers", lambda: set())
        covered = _unit_declared_timers()
        missing = _timer_unit_files() - _declared_timers() - covered

        assert covered == {"declared.timer"}
        assert missing == {"undeclared.timer"}, (
            "the key must cover the timer that carries it and nothing else"
        )

    def test_a_key_with_no_value_is_not_a_threshold(self, tmp_path, monkeypatch):
        """`X-DeadManStaleness=` alone names a budget without stating one.

        The generator's parse_duration raises on an empty value and breaks the
        install, so this guard must not treat the same line as covered -- a
        timer accepted here and refused there fails at install time with a
        message about a file CI already blessed.
        """
        scratch = tmp_path / "infrastructure"
        scratch.mkdir()
        (scratch / "empty.timer").write_text(f"[Unit]\n{DEADMAN_KEY}=\n")

        monkeypatch.setattr(_this_module(), "INFRA", scratch)
        covered = _unit_declared_timers()

        assert covered == set()
