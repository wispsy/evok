"""Read-only metadata for Python projects described by pyproject.toml."""

from __future__ import annotations

import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType


def _freeze(value):
    if isinstance(value, dict):
        return MappingProxyType({key: _freeze(item) for key, item in value.items()})
    if isinstance(value, list):
        return tuple(_freeze(item) for item in value)
    return value


def _table(data, name):
    table = data.get(name, {})
    if not isinstance(table, Mapping):
        raise TypeError(f"{name} must be a table")
    return table


def _string(data, name):
    value = data.get(name)
    if value is not None and not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    return value


def _strings(data, name):
    values = data.get(name, ())
    if not isinstance(values, tuple) or any(not isinstance(value, str) for value in values):
        raise ValueError(f"{name} must be an array of strings")
    return values


def _entries(data, name):
    values = _table(data, name)
    if any(not isinstance(value, str) for value in values.values()):
        raise ValueError(f"{name} must map names to strings")
    return MappingProxyType(dict(values))


@dataclass(frozen=True)
class BuildSystem:
    requires: tuple[str, ...]
    backend: str | None
    backend_path: tuple[str, ...]


@dataclass(frozen=True)
class ProjectMetadata:
    name: str | None
    version: str | None
    description: str | None
    requires_python: str | None
    dependencies: tuple[str, ...]
    optional_dependencies: Mapping[str, tuple[str, ...]]
    scripts: Mapping[str, str]
    gui_scripts: Mapping[str, str]
    entry_points: Mapping[str, Mapping[str, str]]
    dynamic: tuple[str, ...]


@dataclass(frozen=True)
class Project:
    root: Path
    metadata: ProjectMetadata
    build_system: BuildSystem
    config: Mapping

    @property
    def name(self) -> str | None:
        return self.metadata.name

    @property
    def version(self) -> str | None:
        return self.metadata.version

    @classmethod
    def load(cls, directory: Path | str = ".") -> Project:
        """Read project configuration without importing project code or running a backend."""
        root = Path(directory).expanduser().resolve()
        with (root / "pyproject.toml").open("rb") as stream:
            config = _freeze(tomllib.load(stream))
        declared = _table(config, "project")
        build = _table(config, "build-system")
        extras = _table(declared, "optional-dependencies")
        entry_points = _table(declared, "entry-points")
        return cls(
            root,
            ProjectMetadata(
                name=_string(declared, "name"),
                version=_string(declared, "version"),
                description=_string(declared, "description"),
                requires_python=_string(declared, "requires-python"),
                dependencies=_strings(declared, "dependencies"),
                optional_dependencies=MappingProxyType(
                    {extra: _strings(extras, extra) for extra in extras}
                ),
                scripts=_entries(declared, "scripts"),
                gui_scripts=_entries(declared, "gui-scripts"),
                entry_points=MappingProxyType(
                    {group: _entries(entry_points, group) for group in entry_points}
                ),
                dynamic=_strings(declared, "dynamic"),
            ),
            BuildSystem(
                requires=_strings(build, "requires"),
                backend=_string(build, "build-backend"),
                backend_path=_strings(build, "backend-path"),
            ),
            config,
        )
