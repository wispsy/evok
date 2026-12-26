"""Plan and produce pure-Python distribution artifacts."""

from __future__ import annotations

import base64
import csv
import fnmatch
import gzip
import hashlib
import io
import os
import re
import tarfile
import tempfile
import zipfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Literal

from evok_build._paths import glob_paths
from evok_build.metadata import build_metadata, normalize_version
from evok_build.project import Project

BuildTarget = Literal["wheel", "sdist", "editable"]
_NAME = re.compile(r"[a-zA-Z0-9](?:[a-zA-Z0-9._-]*[a-zA-Z0-9])?")
_DATA_SCHEMES = {"purelib", "platlib", "headers", "scripts", "data"}


@dataclass(frozen=True)
class BuildFile:
    path: Path
    archive_path: str
    reason: str


@dataclass(frozen=True)
class BuildPlan:
    project_root: Path
    target: BuildTarget
    filename: str
    files: tuple[BuildFile, ...]
    generated: tuple[str, ...]


@dataclass(frozen=True)
class BuildArtifact:
    path: Path
    target: BuildTarget
    sha256: str


def _path(root: Path, relative: str) -> Path:
    path = Path(relative)
    if path.is_absolute() or ".." in path.parts or not (root / path).resolve().is_relative_to(root):
        raise ValueError(f"Expected a path within the project, got {relative!r}")
    return path


def _patterns(value, key: str) -> tuple[str, ...]:
    if not isinstance(value, tuple) or any(not isinstance(pattern, str) for pattern in value):
        raise ValueError(f"{key} must be an array of glob strings")
    return value


def _pattern_parts(pattern: str) -> tuple[str, ...]:
    if not pattern or ":" in pattern or ".." in pattern.split("/"):
        raise ValueError(f"Expected a relative glob, got {pattern!r}")
    # fnmatch and pathlib use bracket expressions to match literal glob characters.
    escaped = re.sub(r"\\([*?\[\]])", lambda match: f"[{match[1]}]", pattern)
    if "\\" in escaped:
        raise ValueError(f"Invalid glob escape in {pattern!r}")
    return PurePosixPath(escaped.lstrip("/")).parts


def _glob_match(path: tuple[str, ...], pattern: tuple[str, ...]) -> bool:
    if not pattern:
        return not path
    if pattern[0] == "**":
        return any(_glob_match(path[index:], pattern[1:]) for index in range(len(path) + 1))
    return bool(
        path and fnmatch.fnmatchcase(path[0], pattern[0]) and _glob_match(path[1:], pattern[1:])
    )


def _excluded(path: Path, patterns: tuple[tuple[bool, tuple[str, ...]], ...]) -> bool:
    prefixes = [parent.parts for parent in (*path.parents, path) if parent.parts]
    for anchored, parts in patterns:
        for prefix in prefixes:
            starts = range(1) if anchored else range(len(prefix))
            if any(_glob_match(prefix[index:], parts) for index in starts):
                return True
    return False


def _files(path: Path):
    if path.is_file():
        yield path
    elif path.is_dir():
        for directory, children, files in os.walk(path):
            children.sort()
            for filename in sorted(files):
                yield Path(directory) / filename


class Builder:
    """Inspect or build a project without importing its source code."""

    def __init__(self, project: Project | Path | str):
        self.project = project if isinstance(project, Project) else Project.load(project)
        tool_settings = self.project.config.get("tool", {})
        self.settings = tool_settings.get(
            "evok-build", tool_settings.get("uv", {}).get("build-backend", {})
        )
        metadata = self.project.metadata
        if not metadata.name or not _NAME.fullmatch(metadata.name):
            raise ValueError("A valid project.name is required")
        if not metadata.version:
            raise ValueError("A static project.version is required")
        if metadata.dynamic:
            raise ValueError(
                f"Dynamic project metadata is unsupported: {', '.join(metadata.dynamic)}"
            )
        for group, table in (("console_scripts", "scripts"), ("gui_scripts", "gui-scripts")):
            if group in metadata.entry_points:
                raise ValueError(f"Use [project.{table}] instead of [project.entry-points.{group}]")
        self.module_name = re.sub(r"[-_.]+", "_", metadata.name).lower()
        self.version = normalize_version(metadata.version)
        self.stem = f"{self.module_name}-{self.version}"

    def _package_files(self, root: Path, source: Path):
        name = self.module_name
        if name.endswith("_stubs"):
            name = name.removesuffix("_stubs") + "-stubs"
        include = self.settings.get("module-name", name)
        include = (include,) if isinstance(include, str) else _patterns(include, "module-name")
        namespace = self.settings.get("namespace", False)
        if not isinstance(namespace, bool):
            raise TypeError("namespace must be a boolean")
        for module in include:
            parts = module.split(".")
            if any(not part.removesuffix("-stubs").isidentifier() for part in parts):
                raise ValueError(f"Invalid module name {module!r}")
            package = root / _path(root, source.joinpath(*parts).as_posix())
            location = package if package.is_dir() else package.with_suffix(".py")
            if not location.exists():
                raise ValueError(f"Module {module!r} was not found in {source}")
            initializer = (
                "__init__.pyi" if any(part.endswith("-stubs") for part in parts) else "__init__.py"
            )
            if not namespace and location.is_dir() and not (location / initializer).is_file():
                raise ValueError(f"Module {module!r} requires {initializer} or namespace = true")
            yield from _files(location)

    def _special_files(self, root):
        declared = self.project.config["project"]
        readme = declared.get("readme")
        readme_path = readme.get("file") if isinstance(readme, Mapping) else readme
        if readme_path:
            path = _path(root, readme_path)
            if not (root / path).is_file():
                raise ValueError(f"Readme {readme_path!r} was not found")
            yield path, "project readme"
        license_table = declared.get("license")
        if isinstance(license_table, Mapping) and license_table.get("file"):
            path = _path(root, license_table["file"])
            if not (root / path).is_file():
                raise ValueError(f"License file {path!s} was not found")
            yield path, "license file"
        for pattern in _patterns(declared.get("license-files", ()), "license-files"):
            if pattern.startswith("/") or not re.fullmatch(r"[\w ./?*\[\]-]+", pattern):
                raise ValueError(f"Invalid license-files pattern {pattern!r}")
            parts = _pattern_parts(pattern)
            if parts and parts[-1] == "**":
                parts += ("*",)
            matches = sorted(path for path in glob_paths(root, parts) if path.is_file())
            if not matches:
                raise ValueError(f"License pattern {pattern!r} did not match any files")
            for path in matches:
                yield _path(root, path.relative_to(root).as_posix()), "license file"

    def plan(self, target: BuildTarget) -> BuildPlan:
        if target not in ("wheel", "sdist", "editable"):
            raise ValueError(f"Unknown distribution target {target!r}")
        root = self.project.root
        source = _path(
            root, self.settings.get("module-root", "src" if (root / "src").is_dir() else "")
        )
        excludes = _patterns(self.settings.get("source-exclude", ()), "source-exclude")
        if target != "sdist":
            excludes += _patterns(self.settings.get("wheel-exclude", ()), "wheel-exclude")
        defaults = self.settings.get("default-excludes", True)
        if not isinstance(defaults, bool):
            raise TypeError("default-excludes must be a boolean")
        if defaults:
            excludes += ("__pycache__", "*.pyc", "*.pyo")
        exclude_patterns = tuple((p.startswith("/"), _pattern_parts(p)) for p in excludes)
        chosen: dict[str, BuildFile] = {}

        def add(path: Path, archive: str, reason: str):
            path = _path(root, path.as_posix())
            if archive in chosen and chosen[archive].path != path:
                raise ValueError(f"Multiple files map to {archive}")
            chosen.setdefault(archive, BuildFile(path, archive, reason))

        def add_source(location: Path, archive_root: Path, prefix: str, reason: str):
            path = location.relative_to(root)
            if not _excluded(path, exclude_patterns):
                add(path, prefix + path.relative_to(archive_root).as_posix(), reason)

        for location in self._package_files(root, source):
            if target != "editable":
                add_source(
                    location, source if target == "wheel" else Path(), "", "package source or data"
                )

        data = self.settings.get("data", {})
        if not isinstance(data, Mapping) or data.keys() - _DATA_SCHEMES:
            raise ValueError("data must map supported wheel installation schemes to directories")
        for scheme, directory in data.items():
            path = _path(root, directory)
            if not (root / path).is_dir():
                raise ValueError(f"Missing wheel data directory {directory!r}")
            for location in _files(root / path):
                if target == "sdist":
                    add_source(location, Path(), "", "wheel data")
                else:
                    add_source(location, path, f"{self.stem}.data/{scheme}/", "wheel data")

        if target == "sdist":
            add(Path("pyproject.toml"), "pyproject.toml", "build configuration")
            for pattern in _patterns(self.settings.get("source-include", ()), "source-include"):
                parts = _pattern_parts(pattern)
                # Include files at every depth when a pattern ends in "**".
                if parts and parts[-1] == "**":
                    parts += ("*",)
                if parts:
                    for location in glob_paths(root, parts):
                        if location.is_file():
                            add_source(location, Path(), "", "source include")
        dist_info = f"{self.stem}.dist-info"
        for path, reason in self._special_files(root):
            if target == "sdist":
                add(path, path.as_posix(), reason)
            elif reason == "license file":
                add(path, f"{dist_info}/licenses/{path.as_posix()}", reason)

        files = tuple(chosen[archive] for archive in sorted(chosen))
        if target == "sdist":
            return BuildPlan(root, target, f"{self.stem}.tar.gz", files, ("PKG-INFO",))
        generated = [f"{dist_info}/METADATA", f"{dist_info}/WHEEL"]
        metadata = self.project.metadata
        if metadata.scripts or metadata.gui_scripts or metadata.entry_points:
            generated.append(f"{dist_info}/entry_points.txt")
        if target == "editable":
            generated.append(f"{self.module_name}.pth")
        generated.append(f"{dist_info}/RECORD")
        return BuildPlan(root, target, f"{self.stem}-py3-none-any.whl", files, tuple(generated))

    def _metadata(self) -> bytes:
        license_paths = tuple(
            sorted(
                {
                    path
                    for path, reason in self._special_files(self.project.root)
                    if reason == "license file"
                }
            )
        )
        return build_metadata(self.project, self.version, license_paths)

    def _entries(self) -> bytes:
        meta = self.project.metadata
        groups = {
            **meta.entry_points,
            "console_scripts": meta.scripts,
            "gui_scripts": meta.gui_scripts,
        }
        return "".join(
            f"[{group}]\n"
            + "".join(f"{name} = {value}\n" for name, value in sorted(entries.items()))
            for group, entries in sorted(groups.items())
            if entries
        ).encode()

    def _wheel_metadata(self, plan: BuildPlan) -> dict[str, bytes]:
        dist_info = f"{self.stem}.dist-info/"
        metadata = {
            dist_info + "METADATA": self._metadata(),
            dist_info + "WHEEL": (
                b"Wheel-Version: 1.0\nGenerator: evok-build\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
            ),
        }
        if dist_info + "entry_points.txt" in plan.generated:
            metadata[dist_info + "entry_points.txt"] = self._entries()
        for entry in plan.files:
            if entry.archive_path.startswith(dist_info):
                metadata[entry.archive_path] = (plan.project_root / entry.path).read_bytes()
        return metadata

    def prepare_metadata(self, plan: BuildPlan, directory: Path | str) -> str:
        """Write the metadata for a wheel build without producing the wheel."""
        if plan.target not in ("wheel", "editable") or plan != self.plan(plan.target):
            raise ValueError("Expected the current wheel or editable build plan")
        root = Path(directory)
        for name, content in self._wheel_metadata(plan).items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        return f"{self.stem}.dist-info"

    def _wheel(self, output, plan: BuildPlan, metadata_directory: Path | str | None) -> None:
        records = io.StringIO(newline="")
        record_writer = csv.writer(records, lineterminator="\n")
        metadata = self._wheel_metadata(plan)
        if metadata_directory is not None:
            directory = Path(metadata_directory)
            prefix = f"{self.stem}.dist-info"
            prepared = {
                f"{prefix}/{path.relative_to(directory).as_posix()}": path.read_bytes()
                for path in directory.rglob("*")
                if path.is_file()
            }
            if any(prepared.get(name) != content for name, content in metadata.items()):
                raise ValueError("Prepared wheel metadata no longer matches the project")
            metadata = prepared
        with zipfile.ZipFile(output, "w") as archive:

            def write(name, data, mode=0o644):
                info = zipfile.ZipInfo(name)
                info.create_system = 3
                info.external_attr = (0o100000 | mode) << 16
                archive.writestr(info, data, compress_type=zipfile.ZIP_DEFLATED)
                digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=")
                record_writer.writerow((name, "sha256=" + digest.decode(), len(data)))

            for entry in plan.files:
                if not entry.archive_path.startswith(f"{self.stem}.dist-info/"):
                    path = plan.project_root / entry.path
                    write(
                        entry.archive_path, path.read_bytes(), 0o644 | path.stat().st_mode & 0o111
                    )
            if plan.target == "editable":
                root = plan.project_root
                module_root = self.settings.get(
                    "module-root", "src" if (root / "src").is_dir() else ""
                )
                source = str(root / _path(root, module_root))
                # An ASCII literal preserves the path under any locale used by site.py.
                write(
                    f"{self.module_name}.pth",
                    f"import sys; sys.path.append({source!a})\n".encode(),
                )
            record = plan.generated[-1]
            for name, content in sorted(metadata.items()):
                if name != record:
                    write(name, content)
            record_writer.writerow((record, "", ""))
            info = zipfile.ZipInfo(record)
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            archive.writestr(info, records.getvalue().encode())

    def _sdist(self, output, plan: BuildPlan) -> None:
        with (
            gzip.GzipFile(fileobj=output, filename="", mode="wb", mtime=0) as compressed,
            tarfile.open(fileobj=compressed, mode="w", format=tarfile.PAX_FORMAT) as archive,
        ):

            def write(name, data, mode=0o644):
                info = tarfile.TarInfo(f"{self.stem}/{name}")
                info.size = len(data)
                info.mode = mode
                archive.addfile(info, io.BytesIO(data))

            for entry in plan.files:
                path = plan.project_root / entry.path
                write(entry.archive_path, path.read_bytes(), 0o644 | path.stat().st_mode & 0o111)
            write("PKG-INFO", self._metadata())

    def execute(
        self,
        plan: BuildPlan,
        output_dir: Path | str | None = None,
        *,
        metadata_directory: Path | str | None = None,
    ) -> BuildArtifact:
        """Build the planned artifact and atomically install it in the output directory."""
        if plan != self.plan(plan.target):
            raise ValueError("Build plan does not match the current project file inventory")
        directory = (
            Path(output_dir).resolve() if output_dir is not None else plan.project_root / "dist"
        )
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / plan.filename
        descriptor, name = tempfile.mkstemp(dir=directory)
        temporary = Path(name)
        try:
            with os.fdopen(descriptor, "wb") as output:
                if plan.target == "sdist":
                    self._sdist(output, plan)
                else:
                    self._wheel(output, plan, metadata_directory)
            with temporary.open("rb") as data:
                digest = hashlib.file_digest(data, "sha256").hexdigest()
            temporary.chmod(0o644)
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
        return BuildArtifact(path, plan.target, digest)
