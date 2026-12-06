"""Discover local projects and inspect their dependency order."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType

from evok_build import Builder

from evok.dependency_groups import project_requirements
from evok.markers import marker_applies
from evok.pep440 import BitPackedVersion
from evok.project import Project
from evok.resolver import Requirement, canonical_name, dependency_name


def workspace_builder(project: Project) -> Builder:
    backend = project.build_system.backend
    if backend not in (None, "evok_build.backend", "uv_build"):
        raise ValueError(f"Unsupported workspace build backend for {project.name}: {backend}")
    return Builder(project)


def _settings(project: Project) -> Mapping:
    tool = project.config.get("tool", {})
    settings = tool.get("evok", {}) if isinstance(tool, Mapping) else {}
    return settings if isinstance(settings, Mapping) else {}


def _workspace_table(project: Project) -> Mapping | None:
    table = _settings(project).get("workspace")
    if table is not None and not isinstance(table, Mapping):
        raise TypeError("[tool.evok.workspace] must be a table")
    return table


def check_workspace_sources(project: Project, projects: Mapping[str, Project]) -> None:
    """Validate local source declarations before resolving dependencies."""
    sources = _settings(project).get("sources", {})
    if not isinstance(sources, Mapping):
        raise TypeError("[tool.evok.sources] must be a table")
    names = set()
    for name, source in sources.items():
        normalized = canonical_name(name)
        if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", normalized) or normalized in names:
            raise ValueError(f"Invalid or duplicate source name: {name!r}")
        if (
            not isinstance(source, Mapping)
            or set(source) != {"workspace"}
            or source["workspace"] is not True
        ):
            raise ValueError(f"Source {name!r} must declare workspace = true")
        if normalized not in projects:
            raise ValueError(f"Source {name!r} names a package outside this Evok workspace")
        names.add(normalized)


def _member_projects(root: Project, table: Mapping) -> Mapping[str, Project]:
    unknown = set(table) - {"members"}
    if unknown:
        raise ValueError(f"Unknown workspace settings: {', '.join(sorted(unknown))}")
    patterns = table.get("members", ())
    if not isinstance(patterns, tuple) or any(not isinstance(item, str) for item in patterns):
        raise TypeError("Workspace members must be an array of relative paths or globs")
    paths = set()
    for pattern in patterns:
        relative = Path(pattern)
        if relative.is_absolute() or ".." in relative.parts or relative == Path("."):
            raise ValueError(f"Invalid workspace member path: {pattern!r}")
        matches = sorted(root.root.glob(pattern, case_sensitive=True))
        if not matches:
            raise ValueError(f"Workspace member pattern matched no paths: {pattern!r}")
        for match in matches:
            directory = match.resolve()
            if directory == root.root or not directory.is_relative_to(root.root):
                raise ValueError(f"Workspace member escapes its root: {match}")
            manifest = directory / "pyproject.toml"
            if not manifest.is_file() or manifest.is_symlink():
                raise ValueError(f"Workspace member needs a pyproject.toml: {match}")
            paths.add(directory)

    projects = {}
    declarations = [root] if "project" in root.config else []
    declarations.extend(Project.load(path) for path in sorted(paths))
    for project in declarations:
        name = project.name
        if not name or not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?", name):
            raise ValueError(f"Workspace project needs a valid static name: {project.root}")
        if not project.version:
            raise ValueError(f"Workspace project needs a static version: {project.root}")
        if project.root != root.root and _workspace_table(project) is not None:
            raise ValueError(f"Nested workspace at {project.root}")
        normalized = canonical_name(name)
        if normalized in projects:
            raise ValueError(f"Duplicate workspace project name: {name}")
        projects[normalized] = project
    if not projects:
        raise ValueError("Workspace contains no projects")
    return MappingProxyType(dict(sorted(projects.items())))


@dataclass(frozen=True)
class WorkspaceGraph:
    """Local dependency edges keyed by normalized project name."""

    dependencies: Mapping[str, tuple[str, ...]]

    def order(self, packages: tuple[str, ...] = ()) -> tuple[str, ...]:
        """Return prerequisites before their dependents, optionally for a subset."""
        ordered: dict[str, None] = {}

        def visit(name: str, parents: tuple[str, ...]) -> None:
            if name in parents:
                raise ValueError(f"Workspace dependency cycle: {' -> '.join((*parents, name))}")
            if name in ordered:
                return
            if name not in self.dependencies:
                raise ValueError(f"Unknown workspace project: {name!r}")
            for dependency in self.dependencies[name]:
                visit(dependency, (*parents, name))
            ordered[name] = None

        targets = sorted({canonical_name(name) for name in packages}) or self.dependencies
        for name in targets:
            visit(name, ())
        return tuple(ordered)


@dataclass(frozen=True)
class Workspace:
    """The root configuration and named local projects in an Evok workspace."""

    root_project: Project
    projects: Mapping[str, Project]

    @property
    def root(self) -> Path:
        return self.root_project.root

    @classmethod
    def discover(cls, path: Path | str = ".") -> Workspace | None:
        """Find the workspace containing the current project or workspace root."""
        directory = Path(path).expanduser().resolve()
        closest = None
        for parent in (directory, *directory.parents):
            if not (parent / "pyproject.toml").is_file():
                continue
            project = Project.load(parent)
            if closest is None and "project" in project.config:
                closest = project.root
            table = _workspace_table(project)
            if table is not None:
                projects = _member_projects(project, table)
                if (
                    closest is None
                    or closest == project.root
                    or any(member.root == closest for member in projects.values())
                ):
                    check_workspace_sources(project, projects)
                    for member in projects.values():
                        if member.root != project.root:
                            check_workspace_sources(member, projects)
                    return cls(project, projects)
                return None
        return None

    def graph(
        self, *, include_build: bool = False, applies: Callable[[str], bool] = marker_applies
    ) -> WorkspaceGraph:
        """Compute local edges for active requirements on this interpreter."""
        edges = {}
        for name, project in self.projects.items():
            declarations = project_requirements(project)
            if include_build:
                declarations += project.build_system.requires
            dependencies = set()
            for declaration in declarations:
                dependency = dependency_name(declaration)
                if dependency not in self.projects:
                    continue
                requirement = Requirement.for_current_environment(declaration, applies=applies)
                if requirement is None:
                    continue
                version = self.projects[dependency].version
                assert version is not None
                if not requirement.specifier.contains(BitPackedVersion(version)):
                    raise ValueError(
                        f"{name} requires {declaration}, but the workspace provides "
                        f"{dependency}=={version}"
                    )
                dependencies.add(dependency)
            edges[name] = tuple(sorted(dependencies))
        return WorkspaceGraph(MappingProxyType(edges))
