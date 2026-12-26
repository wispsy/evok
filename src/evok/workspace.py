"""Discover local projects and inspect their dependency order."""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType

from evok_build import Builder
from evok_build._paths import glob_paths

from evok.dependency_groups import project_requirements
from evok.index import LocalDirectorySource, LocalWheelSource
from evok.markers import marker_applies
from evok.metadata import PyPISimpleClient
from evok.pep440 import BitPackedVersion
from evok.project import Project
from evok.resolver import Requirement, canonical_name, dependency_name
from evok.wheel_tags import WheelName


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


@dataclass(frozen=True)
class NamedIndexSource:
    name: str


SourceClaim = str | LocalWheelSource | LocalDirectorySource | NamedIndexSource


def declared_indexes(project: Project) -> dict[str, str]:
    table = _settings(project).get("indexes", {})
    if not isinstance(table, Mapping):
        raise TypeError("[tool.evok.indexes] must map index names to Simple API URLs")
    indexes = {}
    for name, url in table.items():
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*", name) or not isinstance(url, str):
            raise ValueError(f"Invalid named index: {name!r}")
        indexes[name] = PyPISimpleClient(url).index_url
    return indexes


def _source_location(value: str, project: Project, root: Path | None) -> str:
    path = Path(value)
    normalized = (
        os.path.normpath(path) if path.is_absolute()
        else os.path.relpath(project.root / path, root or project.root)
    )
    return Path(normalized).as_posix()


def declared_sources(
    project: Project, projects: Mapping[str, Project], *, root: Path | None = None
) -> dict[str, SourceClaim]:
    """Read and validate source claims in a project."""
    sources = _settings(project).get("sources", {})
    if not isinstance(sources, Mapping):
        raise TypeError("[tool.evok.sources] must be a table")
    claims = {}
    for name, source in sources.items():
        normalized = canonical_name(name)
        if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", normalized) or normalized in claims:
            raise ValueError(f"Invalid or duplicate source name: {name!r}")
        if isinstance(source, Mapping) and set(source) in ({"path"}, {"path", "editable"}):
            value, editable = source["path"], source.get("editable", False)
            if not isinstance(value, str) or not value or type(editable) is not bool:
                raise ValueError(f"Source {name!r} requires a directory path and an optional editable boolean")
            claims[normalized] = LocalDirectorySource(_source_location(value, project, root), editable)
            continue
        if isinstance(source, Mapping) and set(source) == {"path", "sha256"}:
            value, digest = source["path"], source["sha256"]
            if not isinstance(value, str) or not value or not isinstance(digest, str):
                raise ValueError(f"Source {name!r} requires a wheel path and SHA256")
            path = Path(value)
            wheel = WheelName.parse(path.name)
            if (
                wheel is None or canonical_name(wheel.distribution) != normalized
                or not re.fullmatch(r"[a-fA-F0-9]{64}", digest)
            ):
                raise ValueError(f"Source {name!r} requires a matching wheel filename and SHA256")
            claims[normalized] = LocalWheelSource(_source_location(value, project, root), digest.lower())
            continue
        if not isinstance(source, Mapping) or len(source) != 1:
            raise ValueError(f"Source {name!r} must declare workspace, index, a directory, or a hashed wheel")
        kind, enabled = next(iter(source.items()))
        if kind == "index" and isinstance(enabled, str) and enabled:
            claims[normalized] = NamedIndexSource(enabled)
            continue
        if kind not in {"workspace", "index"} or enabled is not True:
            raise ValueError(f"Source {name!r} must declare workspace = true or index = true")
        if kind == "workspace" and normalized not in projects:
            raise ValueError(f"Source {name!r} names a package outside this Evok workspace")
        claims[normalized] = kind
    return claims


def _member_projects(root: Project, table: Mapping) -> Mapping[str, Project]:
    unknown = set(table) - {"members", "source-policy", "package"}
    if unknown:
        raise ValueError(f"Unknown workspace settings: {', '.join(sorted(unknown))}")
    patterns = table.get("members", ())
    if not isinstance(patterns, tuple) or any(not isinstance(item, str) for item in patterns):
        raise TypeError("Workspace members must be an array of relative paths or globs")
    paths = set()
    for pattern in patterns:
        relative = Path(pattern)
        if relative.anchor or ".." in relative.parts or not relative.parts:
            raise ValueError(f"Invalid workspace member path: {pattern!r}")
        directory_only = pattern.endswith((os.sep, os.altsep or os.sep))
        matches = sorted(
            path for path in glob_paths(root.root, relative.parts)
            if not directory_only or path.is_dir()
        )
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
    package = table.get("package", True)
    if not isinstance(package, bool):
        raise TypeError("Workspace package must be a boolean")
    declarations = [root] if package and "project" in root.config else []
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
    sources: Mapping[str, SourceClaim]
    source_policy: str

    @property
    def root(self) -> Path:
        return self.root_project.root

    @property
    def root_is_package(self) -> bool:
        return any(project.root == self.root for project in self.projects.values())

    @property
    def local_names(self) -> frozenset[str]:
        return frozenset(
            name
            for name, project in self.projects.items()
            if self.sources.get(name) == "workspace"
            or project.root == self.root
            or (self.source_policy == "implicit" and name not in self.sources)
        )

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
                    policy = table.get("source-policy", "explicit")
                    if policy not in ("explicit", "implicit"):
                        raise ValueError("Workspace source-policy must be 'explicit' or 'implicit'")
                    sources = declared_sources(project, projects)
                    for member in projects.values():
                        if member.root == project.root:
                            continue
                        if "indexes" in _settings(member):
                            raise ValueError(f"Declare named indexes in the workspace root: {member.root}")
                        for name, kind in declared_sources(member, projects, root=project.root).items():
                            if sources.setdefault(name, kind) != kind:
                                raise ValueError(f"Conflicting workspace source declarations for {name}")
                    if (
                        project.name and canonical_name(project.name) in projects
                        and projects[canonical_name(project.name)].root == project.root
                        and sources.get(canonical_name(project.name)) not in (None, "workspace")
                    ):
                        raise ValueError("The workspace root project is always installed editably")
                    return cls(project, projects, MappingProxyType(sources), policy)
                return None
        return None

    def graph(
        self, *, include_build: bool = False, applies: Callable[[str], bool] = marker_applies
    ) -> WorkspaceGraph:
        """Compute local edges for active requirements on this interpreter."""
        edges = {}
        local = self.local_names
        for name, project in self.projects.items():
            declarations = project_requirements(project)
            if include_build:
                declarations += project.build_system.requires
            dependencies = set()
            for declaration in declarations:
                dependency = dependency_name(declaration)
                if dependency not in local:
                    continue
                requirement = Requirement.for_current_environment(declaration, applies=applies)
                if requirement is None:
                    continue
                if requirement.url is not None:
                    raise ValueError(f"{name} declares a direct wheel for workspace package {dependency}")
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
