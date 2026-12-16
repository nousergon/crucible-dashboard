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

The budget.yaml half is unchanged and stays: budget.yaml is still the curated
surface, it still wins a disagreement, and a timer THIS repo installs still
takes a row here rather than relying on the key.

ONE DEFINITION OF THE KEY, NOT TWO. The key's name is spelled in exactly one
place: `DEADMAN_KEY` in `generate-box-manifest.py`, because that is the only
file that PARSES it. This module IMPORTS that constant rather than re-typing
the literal, and exercises the generator's real `unit_declared_staleness` over
real unit files — an equality test between two definitions detects drift after
it happened and prevents nothing. The tests at the end of this file pin the
accepted registration path, so this explanation and the code it describes fail
together.
"""

from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path
from types import ModuleType

REPO = Path(__file__).resolve().parents[1]
INFRA = REPO / "infrastructure"
BUDGET = INFRA / "systemd" / "resource-limits" / "budget.yaml"
MANIFEST_GENERATOR = INFRA / "generate-box-manifest.py"


def _manifest_generator() -> ModuleType:
    """Import `generate-box-manifest.py` as a module.

    Hyphens make the filename un-importable by name, so it is loaded from its
    path once and cached in `sys.modules` under the same path string. Done in a
    helper rather than at module scope so a syntax error surfaces inside the
    tests that need the generator instead of failing collection for the whole
    file.
    """
    key = str(MANIFEST_GENERATOR)
    cached = sys.modules.get(key)
    if cached is not None:
        return cached
    spec = importlib.util.spec_from_file_location(key, MANIFEST_GENERATOR)
    assert spec is not None and spec.loader is not None, (
        f"cannot load a module spec from {MANIFEST_GENERATOR}"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[key] = module
    spec.loader.exec_module(module)
    return module


#: The `[Unit]` key a timer uses to declare its own dead-man threshold.
#: IMPORTED, never re-typed: `generate-box-manifest.py` is the only place the
#: spelling of this key is defined, because it is the only place that PARSES it.
#: A second literal here would be a second definition, and an equality test
#: between two definitions detects drift without preventing it.
#:
#: Read through a function at each use site, NOT bound at module scope, so the
#: loader's promise above holds: a broken generator fails the tests that read
#: it rather than failing collection for the whole file.
def deadman_key() -> str:
    """The `[Unit]` dead-man key exactly as `generate-box-manifest.py` spells it."""
    key: str = _manifest_generator().DEADMAN_KEY
    return key


# `- unit: foo.timer` under the `timers:` block. The service block uses the same
# key, so the `.timer` suffix is what selects timer rows - and it is also what
# makes a row for a *.service impossible to mistake for one.
_DECLARED_RE = re.compile(r"^\s*-\s*unit:\s*(\S+\.timer)\s*$", re.MULTILINE)

# `systemctl enable foo.timer` / `systemctl enable --now foo.timer`, with an
# optional sudo and optional leading whitespace or `if `.
_ENABLE_RE = re.compile(r"systemctl\s+enable(?:\s+--now)?\s+(\S+\.timer)")


def _declared_timers() -> set[str]:
    return set(_DECLARED_RE.findall(BUDGET.read_text()))


def _timer_unit_files() -> set[str]:
    return {p.name for p in INFRA.rglob("*.timer")}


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
    """A unit file shipped here is a timer we intend to run. It needs a budget."""
    missing = _timer_unit_files() - _declared_timers()
    assert not missing, _fail_message(missing, "This repo ships a timer unit file")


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


def _write_timer(dir_: Path, name: str, body: str) -> None:
    (dir_ / name).write_text(body)


def test_the_unit_declared_key_accepted_by_the_generator_is_read_back(tmp_path):
    """The `[Unit]` half of the contract, exercised against the real parser.

    The docstring above states that a foreign repo's timer carries its own
    threshold as the unit-level key under `[Unit]`, merged into
    `TIMER_MAX_STALENESS` by `generate-box-manifest.py`. This runs that
    generator's own `unit_declared_staleness` over real unit files, so what is
    asserted is the parser that ships rather than a re-implementation of it.

    Deliberately NOT a second definition of the key: the name used below is the
    generator's constant, read through `deadman_key()`. That is the difference
    between pinning the accepted registration path and letting an equality test
    tell us, after the fact, that it stopped being one.
    """
    _write_timer(
        tmp_path,
        "foreign-owned.timer",
        "[Unit]\n"
        "Description=armed by another repo\n"
        f"{deadman_key()}=45m\n"
        "\n"
        "[Timer]\n"
        "OnCalendar=daily\n",
    )
    # A timer with no key at all must stay OUT of the mapping: an absent
    # declaration is uncovered, and defaulting it to something would report a
    # missing threshold as covered.
    _write_timer(
        tmp_path,
        "undeclared.timer",
        "[Unit]\nDescription=no threshold\n\n[Timer]\nOnCalendar=daily\n",
    )

    found = _manifest_generator().unit_declared_staleness(tmp_path)

    assert found == {"foreign-owned.timer": 45 * 60}, (
        "generate-box-manifest.py no longer accepts the unit-level dead-man "
        "key this test's docstring says it does. Re-derive the contract before "
        "changing either side."
    )


def test_a_malformed_unit_threshold_raises_rather_than_defaulting(tmp_path):
    """A threshold that silently became a wrong number reports as covered.

    Matches `parse_duration`'s stated contract, which the generator's docstring
    quotes as the reason a bad key must break the install rather than the 03:00
    watchdog.
    """
    _write_timer(
        tmp_path,
        "typo.timer",
        f"[Unit]\n{deadman_key()}=45minutes\n\n[Timer]\nOnCalendar=daily\n",
    )
    try:
        _manifest_generator().unit_declared_staleness(tmp_path)
    except ValueError:
        return
    raise AssertionError(
        f"a malformed {deadman_key()}= value was accepted instead of raising; a "
        "threshold that silently became a wrong number reports as covered"
    )


def test_the_generator_docstring_still_describes_the_key_it_reads():
    """The explanation has to stay TRUE, or it becomes a dead reference.

    This file's docstring and the generator's both explain the out-of-repo case
    by naming the unit-level key and the consumer that reads it. When the
    accepted registration path changes, the prose is the half nobody re-reads —
    so it is pinned here as text, beside the parser test that would fail in the
    same commit.
    """
    generator_doc = _manifest_generator().__doc__ or ""
    assert deadman_key() in generator_doc, (
        "generate-box-manifest.py's docstring no longer names the unit-level "
        "key it accepts; the explanation is then describing a key the code "
        "does not read"
    )
    assert "box_health.sh" in generator_doc, (
        "the generator's docstring must still name the consumer that reads the "
        "merged thresholds"
    )
    # The merged value has to LAND somewhere the watchdog reads, or the key is
    # parsed and discarded.
    assert "TIMER_MAX_STALENESS" in generator_doc, (
        "the generator's docstring must still name the variable the merged "
        "thresholds are rendered into"
    )


def test_a_commented_out_enable_is_not_harvested_as_an_installer(tmp_path):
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
    import sys

    mod = sys.modules[__name__]

    scratch = tmp_path / "infrastructure"
    scratch.mkdir()
    (scratch / "install-fake.sh").write_text(
        "#!/bin/bash\n"
        "# systemctl enable --now commented-out.timer\n"
        "   # systemctl enable --now indented-comment.timer\n"
        "systemctl enable --now really-enabled.timer\n"
    )
    original = mod.INFRA
    try:
        mod.INFRA = scratch
        found = mod._installer_enabled_timers()
    finally:
        mod.INFRA = original

    assert "really-enabled.timer" in found
    assert "commented-out.timer" not in found
    assert "indented-comment.timer" not in found
