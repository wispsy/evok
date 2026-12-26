"""Inputs and resolved dependencies for a locked declared editable."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from pathlib import Path

from evok.filesystem import walk_paths
from evok.index import WheelFile
from evok.metadata import PyPISimpleClient, _validate_index_url
from evok.project import Project
from evok.resolver import canonical_name
from evok.wheel_tags import WheelName

_DIGEST = re.compile(r"[a-f0-9]{64}")


@dataclass(frozen=True)
class EditableBuildLock:
    """Metadata identity and the two isolated build environment selections."""

    metadata_sha256: str
    dependencies: tuple[str, ...]
    extras: tuple[str, ...]
    requires_python: str | None
    bootstrap: tuple[WheelFile, ...]
    build: tuple[WheelFile, ...]

    @classmethod
    def read(cls, data: object, *, named: bool = False) -> EditableBuildLock:
        if not isinstance(data, dict) or set(data) != set(cls.__dataclass_fields__):
            raise ValueError("Invalid declared editable lock record")
        if not isinstance(data["metadata_sha256"], str) or not _DIGEST.fullmatch(
            data["metadata_sha256"]
        ):
            raise ValueError("Invalid editable metadata digest")
        for key in ("dependencies", "extras"):
            values = data[key]
            if not isinstance(values, list) or any(not isinstance(value, str) for value in values):
                raise ValueError(f"Invalid editable {key}")
        requires_python = data["requires_python"]
        if requires_python is not None and not isinstance(requires_python, str):
            raise ValueError("Invalid editable Python requirement")
        bootstrap = _read_build_wheels(data["bootstrap"], named=named)
        build = _read_build_wheels(data["build"], named=named)
        if not set(bootstrap) <= set(build):
            raise ValueError("Editable bootstrap wheels must appear in the full build environment")
        return cls(
            data["metadata_sha256"], tuple(data["dependencies"]), tuple(data["extras"]),
            requires_python, bootstrap, build,
        )


    def record(self) -> dict:
        result = asdict(self)
        for field in ("bootstrap", "build"):
            for wheel in result[field]:
                if wheel["index_url"] is None:
                    del wheel["index_url"]
        return result


def _read_build_wheels(data: object, *, named: bool) -> tuple[WheelFile, ...]:
    if not isinstance(data, list):
        raise TypeError("Invalid editable build wheel list")
    selected = {}
    for row in data:
        fields = {"filename", "url", "sha256", "metadata_sha256", "direct"}
        if named and isinstance(row, dict) and "index_url" in row:
            fields.add("index_url")
        if (
            not isinstance(row, dict)
            or set(row) != fields
            or row["direct"] is not False
            or any(not isinstance(value, str) for key, value in row.items() if key != "direct")
        ):
            raise ValueError("Invalid editable build wheel")
        wheel = WheelFile(**row)
        filename = WheelName.parse(wheel.filename)
        if (
            filename is None or not _DIGEST.fullmatch(wheel.sha256)
            or not _DIGEST.fullmatch(wheel.metadata_sha256)
        ):
            raise ValueError("Invalid editable build wheel identity")
        _validate_index_url(wheel.url)
        if wheel.index_url is not None and PyPISimpleClient(wheel.index_url).index_url != wheel.index_url:
            raise ValueError("Invalid named index URL for an editable build wheel")
        name = canonical_name(filename.distribution)
        if name in selected:
            raise ValueError(f"Duplicate editable build wheel for {name}")
        selected[name] = wheel
    return tuple(selected.values())


def editable_configuration(project: Project) -> str:
    """Hash the files that the supported declared backend uses for metadata."""
    project_settings = project.config["project"]
    tool = project.config.get("tool", {}).get("evok", {}).get("editable", {})
    if not isinstance(tool, Mapping) or set(tool) - {"metadata-inputs"}:
        raise ValueError("[tool.evok.editable] supports only metadata-inputs")
    declared = tool.get("metadata-inputs", ())
    if not isinstance(declared, tuple) or any(not isinstance(path, str) for path in declared):
        raise ValueError("Editable metadata-inputs must list project-relative files")
    if project_settings.get("dynamic") and not declared:
        raise ValueError("Dynamic editable metadata requires explicit metadata-inputs")
    paths = {"pyproject.toml", *declared}
    if project.build_system.backend == "setuptools.build_meta":
        paths.update(
            path for path in ("setup.cfg", "setup.py", "MANIFEST.in")
            if (project.root / path).exists() or (project.root / path).is_symlink()
        )
    readme = project_settings.get("readme")
    if isinstance(readme, Mapping):
        readme = readme.get("file")
    if isinstance(readme, str):
        paths.add(readme)
    for pattern in project_settings.get("license-files", ()):
        paths.update(path.relative_to(project.root).as_posix() for path in project.root.glob(pattern))
    for directory in project.build_system.backend_path:
        backend = (project.root / directory).resolve()
        if not backend.is_relative_to(project.root) or not backend.is_dir():
            raise ValueError("Editable backend-path must stay within the project")
        for directory_path, subdirectories, files in walk_paths(backend):
            subdirectories[:] = [name for name in subdirectories if name != "__pycache__"]
            paths.update(
                (directory_path / name).relative_to(project.root).as_posix()
                for name in files if not name.endswith(".pyc")
            )
    records = []
    for name in sorted(paths):
        relative = Path(name)
        path = project.root / relative
        if (
            relative.is_absolute() or ".." in relative.parts
            or path.resolve() != path or not path.is_file()
        ):
            raise ValueError(f"Editable metadata input must be an in-project regular file: {name}")
        with path.open("rb") as stream:
            records.append((name, hashlib.file_digest(stream, "sha256").hexdigest()))
    return hashlib.sha256(json.dumps(records).encode()).hexdigest()
