"""Versioned declaration of aggregate memory bounds for systemd one-shots."""

from __future__ import annotations

import json
import re
import stat
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import cast

SCHEMA_VERSION = 1
BATCH_PROFILE = Path("/etc/alpha-engine/batch-memory.json")
MIB = 1024**2
_COMPONENT = r"(?:[A-Za-z0-9_.:-]|\\x[0-9A-Fa-f]{2})"
_SLICE = re.compile(rf"(?!-|system\.slice\Z){_COMPONENT}+\.slice")
_MEMBER = re.compile(rf"(?!-){_COMPONENT}+(?:@{_COMPONENT}*)?\.service")
_TEMPLATE_SUFFIX = "@.service"
_PROBE_INSTANCE = "batch-memory-validation"


def template_name(unit: str) -> str | None:
    prefix, at, _ = unit.partition("@")
    return prefix + _TEMPLATE_SUFFIX if at and _MEMBER.fullmatch(unit) is not None else None


def probe_name(member: str, attempt: int = 1) -> str:
    """Use a regular instance to read effective template properties from systemd."""
    suffix = "" if attempt == 1 else f"-{attempt}"
    candidate = member.removesuffix(_TEMPLATE_SUFFIX) + f"@{_PROBE_INSTANCE}{suffix}.service"
    return _name(candidate, _MEMBER, "template validation instance")


@dataclass(frozen=True)
class BatchGroup:
    unit: str
    memory_high_mib: int
    memory_max_mib: int
    memory_swap_max_mib: int
    members: frozenset[str]

    def member_for(self, unit: str) -> str | None:
        if unit in self.members:
            return unit
        template = template_name(unit)
        return template if template in self.members else None

    @property
    def slice_hierarchy(self) -> tuple[str, ...]:
        # In systemd each literal dash introduces a parent slice.
        parts = self.unit.removesuffix(".slice").split("-")
        return tuple("-".join(parts[:i]) + ".slice" for i in range(1, len(parts) + 1))

    @property
    def reserved_mib(self) -> int:
        return self.memory_max_mib + self.memory_swap_max_mib


@dataclass(frozen=True)
class BatchProfile:
    expected_ram_mib: int
    groups: tuple[BatchGroup, ...]

    @property
    def exact_members(self) -> set[str]:
        return {member for group in self.groups for member in group.members
                if not member.endswith(_TEMPLATE_SUFFIX)}

    @property
    def template_probes(self) -> dict[str, str]:
        return {probe_name(member): member for group in self.groups for member in group.members
                if member.endswith(_TEMPLATE_SUFFIX)}


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    entries: dict[str, object] = {}
    for key, value in pairs:
        if key in entries:
            raise ValueError(f"duplicate JSON key {key!r}")
        entries[key] = value
    return entries


def _keys(value: object, expected: set[str], label: str) -> dict[str, object]:
    if not isinstance(value, dict) or value.keys() != expected:
        raise ValueError(f"{label} expects fields {', '.join(sorted(expected))}")
    return cast("dict[str, object]", value)


def _integer(value: object, label: str, minimum: int = 1) -> int:
    if type(value) is not int or value < minimum:
        raise ValueError(f"{label} requires an integer of at least {minimum}")
    return value


def _name(value: object, pattern: re.Pattern[str], label: str) -> str:
    if not isinstance(value, str) or len(value) > 255 or pattern.fullmatch(value) is None:
        raise ValueError(f"{label}: invalid systemd name {value!r}")
    return value


def _items(value: object, label: str) -> list[object]:
    if not isinstance(value, list) or not value:
        raise ValueError(f"{label} requires a nonempty array")
    return cast("list[object]", value)


def _parse(data: object, application_units: Iterable[str]) -> BatchProfile:
    values = _keys(data, {"schema_version", "expected_ram_mib", "groups"}, "profile")
    version = _integer(values["schema_version"], "schema_version")
    if version != SCHEMA_VERSION:
        raise ValueError(f"unsupported schema_version {version}")
    expected_ram = _integer(values["expected_ram_mib"], "expected_ram_mib")
    applications = set(application_units)
    units: set[str] = set()
    all_members: set[str] = set()
    groups: list[BatchGroup] = []
    for entry in _items(values["groups"], "groups"):
        raw = _keys(entry, {
            "unit", "memory_high_mib", "memory_max_mib", "memory_swap_max_mib", "members",
        }, "group")
        unit = _name(raw["unit"], _SLICE, "slice")
        high = _integer(raw["memory_high_mib"], "memory_high_mib")
        maximum = _integer(raw["memory_max_mib"], "memory_max_mib")
        swap = _integer(raw["memory_swap_max_mib"], "memory_swap_max_mib", 0)
        if high > maximum:
            raise ValueError(f"{unit}: memory_high_mib must not exceed memory_max_mib")
        members = [_name(item, _MEMBER, "member") for item in _items(raw["members"], "members")]
        if len(set(members)) != len(members) or all_members.intersection(members):
            raise ValueError(f"{unit}: duplicate member in {', '.join(members)}")
        group = BatchGroup(unit, high, maximum, swap, frozenset(members))
        if unit in units or units.intersection(group.slice_hierarchy) or any(
            unit in prior.slice_hierarchy for prior in groups
        ):
            raise ValueError(f"{unit}: duplicate or nested batch slice")
        for member in members:
            if member.endswith(_TEMPLATE_SUFFIX):
                probe_name(member)
        for application in applications:
            if group.member_for(application) is not None:
                raise ValueError(f"{unit}: batch profile includes application service {application}")
        units.add(unit)
        all_members.update(members)
        groups.append(group)
    for member in sorted(all_members):
        template = template_name(member)
        if template != member and template in all_members:
            raise ValueError(f"{member}: overlaps declared template {template}")
    return BatchProfile(expected_ram, tuple(groups))


def load_batch_profile(
    path: Path = BATCH_PROFILE, *, application_units: Iterable[str] = (),
) -> BatchProfile | None:
    """A missing path enables legacy accounting. A present invalid file refuses."""
    try:
        try:
            path.lstat()
        except FileNotFoundError:
            return None  # Only a missing directory entry means no declaration.
        if not stat.S_ISREG(path.stat().st_mode):
            raise ValueError("requires a regular file")
        data: object = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_object)
        return _parse(data, application_units)
    except (OSError, ValueError, RecursionError) as error:
        raise ValueError(f"batch profile {path}: {error}") from error
