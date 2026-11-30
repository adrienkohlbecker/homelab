#!/usr/bin/env -S uv run
"""Test matrix generation shared by CI and local test runners.

Run directly, it prints every cell of the meta/test.yml matrix as
`machine<TAB>ubuntu<TAB>role` lines, which `mise run test:all` feeds to GNU
parallel.

Reads roles/*/meta/test.yml to produce the (machine, ubuntu, role) cell list
that both test:all and mise-tasks/ci/detect.py consume.
"""

import functools
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import NamedTuple

import yaml

_REPO_ROOT = Path(__file__).resolve().parents[1]
_UBUNTU_CATALOG = yaml.safe_load((_REPO_ROOT / "data" / "ubuntu_releases.yml").read_text())
UBUNTU_RELEASES: dict[str, str] = {
    codename: release["version"] for codename, release in _UBUNTU_CATALOG["releases"].items()
}
MINIMAL_IMAGE_RELEASES: dict[str, str] = {
    codename: release["minimal_image_release"] for codename, release in _UBUNTU_CATALOG["releases"].items()
}
DEFAULT_UBUNTU: str = _UBUNTU_CATALOG["default"]
OTHER_UBUNTUS: tuple[str, ...] = tuple(codename for codename in UBUNTU_RELEASES if codename != DEFAULT_UBUNTU)


def migration_releases() -> tuple[str, str] | None:
    """The (from, to) releases a keep-pools rebuild rehearses.

    Hosts migrate from the oldest catalog release to the newest, whichever one
    is the default, so a new release can be rehearsed before it becomes the
    default. None while the catalog holds a single release.
    """

    def version(codename: str) -> tuple[int, ...]:
        return tuple(int(part) for part in UBUNTU_RELEASES[codename].split("."))

    oldest = min(UBUNTU_RELEASES, key=version)
    newest = max(UBUNTU_RELEASES, key=version)
    return None if oldest == newest else (oldest, newest)


# The qemu fixtures machine.py can boot.
MACHINES = ("minimal", "lab")
DEFAULT_MACHINES = ("lab",)

_ROLE_META_KEYS = {"arm", "base_prerequisites", "machines", "skip", "ubuntu"}


class TestCell(NamedTuple):
    """A (machine, ubuntu, role) triple to test."""

    machine: str
    ubuntu: str
    role: str


@dataclass(frozen=True)
class RoleTestConfig:
    """Validated role-test metadata consumed by local and CI matrix builders."""

    base_prerequisites: bool
    machines: tuple[str, ...]
    ubuntu: tuple[str, ...]
    skip: frozenset[tuple[str, str]]
    # (machine, codename) cells that also run on the ARM lane.
    arm_cells: tuple[tuple[str, str], ...]
    # Guest RAM overrides in MiB, keyed by machine; unlisted machines keep
    # their QemuMachineSpec default.
    memory_mb: Mapping[str, int] = field(default_factory=dict)


class RoleTestConfigError(ValueError):
    """One role metadata file failed schema validation."""

    def __init__(self, path: Path, messages: list[str]) -> None:
        self.messages = tuple(f"{path}: {message}" for message in messages)
        super().__init__("\n".join(self.messages))


def list_testable_roles() -> list[str]:
    """Return all roles with tasks/main.yml, sorted."""
    roles_dir = Path("roles")
    if not roles_dir.exists():
        return []
    return [d.name for d in sorted(roles_dir.iterdir()) if d.is_dir() and (d / "tasks" / "main.yml").exists()]


def load_role_test_config(role: str) -> RoleTestConfig:
    """Load and validate one role's cached test metadata."""

    return _load_role_test_config(Path(f"roles/{role}/meta/test.yml").resolve())


@functools.cache
def _load_role_test_config(meta_path: Path) -> RoleTestConfig:
    """Parse one absolute metadata path once per process."""

    if not meta_path.exists():
        return RoleTestConfig(True, DEFAULT_MACHINES, (), frozenset(), ())
    try:
        data = yaml.safe_load(meta_path.read_text()) or {}
    except yaml.YAMLError as e:
        raise RoleTestConfigError(meta_path, [f"parse error: {e}"]) from e

    if not isinstance(data, dict):
        raise RoleTestConfigError(meta_path, [f"top-level must be a mapping, got {type(data).__name__}"])

    errors: list[str] = []
    errors.extend(
        f"unknown top-level key {key!r}; expected one of {sorted(_ROLE_META_KEYS)}"
        for key in sorted(set(data) - _ROLE_META_KEYS)
    )

    raw_base_prerequisites = data.get("base_prerequisites", True)
    if isinstance(raw_base_prerequisites, bool):
        base_prerequisites = raw_base_prerequisites
    else:
        errors.append(f"base_prerequisites must be a boolean, got {type(raw_base_prerequisites).__name__}")
        base_prerequisites = True

    raw_machines = data.get("machines")
    machines: list[str] = []
    memory_mb: dict[str, int] = {}
    if raw_machines is None:
        pass
    elif not isinstance(raw_machines, dict):
        errors.append(f"machines must be a mapping, got {type(raw_machines).__name__}")
    else:
        for name, machine_config in raw_machines.items():
            if not isinstance(name, str):
                errors.append(f"machines key must be a string, got {type(name).__name__}")
                continue
            if name not in MACHINES:
                errors.append(f"machines key {name!r} not in {list(MACHINES)}")
            if isinstance(machine_config, dict) and set(machine_config) == {"memory_mb"}:
                value = machine_config["memory_mb"]
                if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                    errors.append(f"machines.{name}.memory_mb must be a positive integer, got {value!r}")
                else:
                    memory_mb[name] = value
            elif machine_config not in (None, {}):
                errors.append(f"machines.{name} accepts only memory_mb")
            machines.append(name)
    if not machines:
        machines = list(DEFAULT_MACHINES)

    raw_ubuntu = data.get("ubuntu")
    ubuntu: list[str] = []
    if raw_ubuntu is None:
        pass
    elif not isinstance(raw_ubuntu, list):
        errors.append(f"ubuntu must be a list, got {type(raw_ubuntu).__name__}")
    else:
        for codename in raw_ubuntu:
            if not isinstance(codename, str):
                errors.append(f"ubuntu entries must be strings, got {type(codename).__name__}")
            elif codename == DEFAULT_UBUNTU:
                errors.append(
                    f"ubuntu lists {DEFAULT_UBUNTU!r}, the default release"
                    " -- it expands to no cell, so drop it (list only extra releases)"
                )
            elif codename not in UBUNTU_RELEASES:
                errors.append(f"ubuntu={codename!r} not in {sorted(UBUNTU_RELEASES)}")
            else:
                ubuntu.append(codename)

    raw_skip = data.get("skip")
    skip: set[tuple[str, str]] = set()
    if raw_skip is not None and not isinstance(raw_skip, dict):
        errors.append(f"skip must be a mapping of cell-spec -> reason, got {type(raw_skip).__name__}")
    elif isinstance(raw_skip, dict):
        for spec, reason in raw_skip.items():
            parts = str(spec).split(":")
            if len(parts) > 2:
                errors.append(f"skip {spec!r}: too many ':' (want machine or machine:codename)")
                continue
            machine = parts[0]
            codename = parts[1] if len(parts) == 2 else DEFAULT_UBUNTU
            if machine not in MACHINES:
                errors.append(f"skip {spec!r}: machine {machine!r} not in {list(MACHINES)}")
            if len(parts) == 2 and codename == DEFAULT_UBUNTU:
                errors.append(
                    f"skip {spec!r}: {DEFAULT_UBUNTU!r} is the default release,"
                    f" so this cancels the base cell -- write {machine!r} if that is intended"
                )
            elif codename not in UBUNTU_RELEASES:
                errors.append(f"skip {spec!r}: ubuntu {codename!r} not in {sorted(UBUNTU_RELEASES)}")
            if not reason or not str(reason).strip():
                errors.append(f"skip {spec!r}: needs a non-empty reason")
            skip.add((machine, codename))

    raw_arm = data.get("arm", [])
    arm_cells: list[tuple[str, str]] = []
    if not isinstance(raw_arm, list):
        errors.append(f"arm must be a list, got {type(raw_arm).__name__}")
    else:
        for entry in raw_arm:
            if not isinstance(entry, str):
                errors.append(f"arm entries must be strings, got {type(entry).__name__}")
                continue
            name, _, codename = entry.partition(":")
            codename = codename or DEFAULT_UBUNTU
            if name not in machines:
                errors.append(f"arm machine {name!r} not in machines {machines}")
            elif codename not in UBUNTU_RELEASES:
                errors.append(f"arm entry {entry!r}: ubuntu {codename!r} not in {sorted(UBUNTU_RELEASES)}")
            elif (name, codename) in skip:
                errors.append(f"arm entry {entry!r} skips its own release")
            elif (name, codename) in arm_cells:
                errors.append(f"duplicate arm machine {entry!r}")
            else:
                arm_cells.append((name, codename))

    errors.extend(
        f"ubuntu={codename!r} expands to no test cell"
        for codename in ubuntu
        if all((machine, codename) in skip for machine in machines)
    )

    if errors:
        raise RoleTestConfigError(meta_path, errors)

    return RoleTestConfig(
        base_prerequisites, tuple(machines), tuple(ubuntu), frozenset(skip), tuple(arm_cells), memory_mb
    )


def build_role_cells(role: str) -> list[TestCell]:
    """Expand a single role into its test cells.

    - One base cell per machine in machines: (machine, DEFAULT_UBUNTU, role)
    - Release cell per (machine, ubuntu) cross-product for each ubuntu
      in meta/test.yml: (machine, codename, role).

    Cells listed under skip: are excluded.
    """
    config = load_role_test_config(role)
    machines = config.machines
    skip = config.skip
    cells = [TestCell(m, DEFAULT_UBUNTU, role) for m in machines if (m, DEFAULT_UBUNTU) not in skip]
    for codename in config.ubuntu:
        cells.extend(TestCell(m, codename, role) for m in machines if (m, codename) not in skip)
    return cells


def build_test_matrix(
    roles: list[str],
    extra_cells: list[TestCell] | None = None,
) -> list[TestCell]:
    """Build the deduplicated, sorted test matrix for the given roles.

    extra_cells: additional cells to merge (used by CI's release-cell
    propagation from changed helper roles to their consumers).
    """
    cells: set[TestCell] = set()
    for role in roles:
        cells.update(build_role_cells(role))
    if extra_cells:
        # Honour skip: for propagated cells too (a consumer's release cell
        # pushed in via CI's helper-fan-out must still drop if skipped).
        cells.update(c for c in extra_cells if (c.machine, c.ubuntu) not in load_role_test_config(c.role).skip)
    return sorted(cells)


def cell_to_ci_spec(cell: TestCell) -> str:
    """Format one cell as a CI spec string."""
    if cell.ubuntu == DEFAULT_UBUNTU:
        return f"{cell.role}:{cell.machine}"
    return f"{cell.role}:{cell.machine}:{cell.ubuntu}"


def cells_to_ci_specs(cells: list[TestCell]) -> list[str]:
    """Format cells as sorted, deduplicated CI spec strings."""
    return sorted({cell_to_ci_spec(c) for c in cells})


def ci_spec_to_cell(spec: str) -> TestCell:
    """Parse a CI spec string into a TestCell."""
    parts = spec.split(":")
    if len(parts) == 2:
        return TestCell(machine=parts[1], ubuntu=DEFAULT_UBUNTU, role=parts[0])
    if len(parts) == 3:
        return TestCell(machine=parts[1], ubuntu=parts[2], role=parts[0])
    raise ValueError(f"Invalid CI spec: {spec!r}")


def build_dispatch_matrix(dispatch_input: str) -> list[TestCell]:
    """Parse a comma-separated dispatch input into cells.

    Tokens without colons are expanded via build_role_cells (with machine
    + release escalation). Tokens with colons are exact CI specs (no
    escalation — the user said what they wanted).
    """
    universe = set(list_testable_roles())
    cells: list[TestCell] = []
    for token in dispatch_input.split(","):
        token = token.strip()
        if not token:
            continue
        role = token.split(":")[0]
        if role not in universe:
            print(
                f"error: role '{role}' is not in the testable universe (no roles/{role}/tasks/main.yml)",
                file=sys.stderr,
            )
            sys.exit(1)
        if ":" in token:
            cells.append(ci_spec_to_cell(token))
        else:
            cells.extend(build_role_cells(token))
    return cells


if __name__ == "__main__":
    for cell in build_test_matrix(list_testable_roles()):
        print("\t".join(cell))
