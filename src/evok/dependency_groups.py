"""Expand PEP 735 dependency groups for a project's environment."""

from collections.abc import Mapping

from evok.project import Project
from evok.resolver import canonical_name, dependency_name


def normalize_groups(groups: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(sorted({canonical_name(group) for group in groups}))


def project_requirements(project: Project, groups: tuple[str, ...] = ()) -> tuple[str, ...]:
    if "project" not in project.config or "dependencies" in project.metadata.dynamic:
        raise ValueError("Installation requires a [project] table with static dependencies")
    return project.metadata.dependencies + group_requirements(project, groups)


def group_requirements(project: Project, groups: tuple[str, ...]) -> tuple[str, ...]:
    if not groups:
        return project.metadata.dependencies

    table = project.config.get("dependency-groups", {})
    if not isinstance(table, Mapping):
        raise TypeError("[dependency-groups] must be a table")
    declarations = {}
    for name, entries in table.items():
        normalized = canonical_name(name)
        if dependency_name(name) != normalized:
            raise ValueError(f"Invalid dependency group name: {name!r}")
        if normalized in declarations:
            raise ValueError(f"Duplicate dependency group name: {name!r}")
        declarations[normalized] = entries

    def expand(name: str, parents: tuple[str, ...]) -> tuple[str, ...]:
        if name in parents:
            raise ValueError(f"Dependency group cycle: {' -> '.join((*parents, name))}")
        if name not in declarations:
            raise ValueError(f"Unknown dependency group: {name!r}")
        entries = declarations[name]
        if not isinstance(entries, tuple):
            raise TypeError(f"Dependency group {name!r} must be an array")
        requirements = []
        for entry in entries:
            if isinstance(entry, str):
                requirements.append(entry)
            elif (
                isinstance(entry, Mapping)
                and set(entry) == {"include-group"}
                and isinstance(entry["include-group"], str)
            ):
                requirements.extend(
                    expand(canonical_name(entry["include-group"]), (*parents, name))
                )
            else:
                raise ValueError(f"Invalid entry in dependency group {name!r}: {entry!r}")
        return tuple(requirements)

    return tuple(
        requirement for name in normalize_groups(groups) for requirement in expand(name, ())
    )
