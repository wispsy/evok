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

from evok_build.project import Project

BuildTarget = Literal["wheel", "sdist"]
_NAME = re.compile(r"[a-zA-Z0-9](?:[a-zA-Z0-9._-]*[a-zA-Z0-9])?")
_VERSION = re.compile(
    r"(?:(?:[0-9]+)!)?[0-9]+(?:\.[0-9]+)*(?:(?:a|b|rc)[0-9]+)?"
    r"(?:\.post[0-9]+)?(?:\.dev[0-9]+)?(?:\+[a-z0-9]+(?:\.[a-z0-9]+)*)?"
)
_IGNORED = {".git", ".venv", ".ruff_cache", ".pytest_cache", "__pycache__", "build", "dist"}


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


def _glob_match(path: tuple[str, ...], pattern: tuple[str, ...]) -> bool:
    if not pattern:
        return not path
    if pattern[0] == "**":
        return any(_glob_match(path[index:], pattern[1:]) for index in range(len(path) + 1))
    return bool(
        path and fnmatch.fnmatchcase(path[0], pattern[0]) and _glob_match(path[1:], pattern[1:])
    )


def _excluded(path: Path, patterns: tuple[str, ...]) -> bool:
    prefixes = [parent.parts for parent in (*path.parents, path) if parent.parts]
    for pattern in patterns:
        parts = PurePosixPath(pattern.lstrip("/")).parts
        for prefix in prefixes:
            starts = range(1) if pattern.startswith("/") else range(len(prefix))
            if any(_glob_match(prefix[index:], parts) for index in starts):
                return True
    return False


def _files(path: Path):
    if path.is_file():
        yield path
    elif path.is_dir():
        for directory, children, files in os.walk(path):
            children[:] = sorted(set(children) - _IGNORED)
            for filename in sorted(files):
                if not filename.endswith((".pyc", ".pyo")) and filename != ".DS_Store":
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
        if not metadata.version or not _VERSION.fullmatch(metadata.version):
            raise ValueError("A static project.version in normalized PEP 440 form is required")
        if metadata.dynamic:
            raise ValueError(
                f"Dynamic project metadata is unsupported: {', '.join(metadata.dynamic)}"
            )
        self.module_name = re.sub(r"[-_.]+", "_", metadata.name).lower()
        self.stem = f"{self.module_name}-{metadata.version}"

    def _package_files(self, root: Path, source: Path, include: tuple[str, ...]):
        for module in include:
            parts = module.split(".")
            if any(not part.removesuffix("-stubs").isidentifier() for part in parts):
                raise ValueError(f"Invalid module name {module!r}")
            package = root / source.joinpath(*parts)
            location = package if package.is_dir() else package.with_suffix(".py")
            if not location.exists():
                raise ValueError(f"Module {module!r} was not found in {source}")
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
            _path(root, pattern)
            for path in sorted(root.glob(pattern)):
                if path.is_file():
                    yield path.relative_to(root), "license file"

    def plan(self, target: BuildTarget) -> BuildPlan:
        if target not in ("wheel", "sdist"):
            raise ValueError(f"Unknown distribution target {target!r}")
        root = self.project.root
        source = _path(
            root, self.settings.get("module-root", "src" if (root / "src").is_dir() else "")
        )
        names = self.settings.get("module-name", self.module_name)
        names = (names,) if isinstance(names, str) else _patterns(names, "module-name")
        source_exclude = _patterns(self.settings.get("source-exclude", ()), "source-exclude")
        wheel_exclude = _patterns(self.settings.get("wheel-exclude", ()), "wheel-exclude")
        chosen = {}

        for location in self._package_files(root, source, names):
            path = location.relative_to(root)
            archive = path.relative_to(source).as_posix() if target == "wheel" else path.as_posix()
            if not _excluded(path, source_exclude) and not (
                target == "wheel" and _excluded(path, wheel_exclude)
            ):
                chosen[path] = (archive, "package source or data")

        if target == "sdist":
            chosen[Path("pyproject.toml")] = ("pyproject.toml", "build configuration")
            for pattern in _patterns(self.settings.get("source-include", ()), "source-include"):
                _path(root, pattern)
                for match in root.glob(pattern):
                    for location in _files(match):
                        path = location.relative_to(root)
                        if not _excluded(path, source_exclude):
                            chosen.setdefault(path, (path.as_posix(), "source include"))
        dist_info = f"{self.stem}.dist-info"
        for path, reason in self._special_files(root):
            if target == "sdist":
                chosen[path] = (path.as_posix(), reason)
            elif reason == "license file":
                chosen[path] = (f"{dist_info}/licenses/{path.as_posix()}", reason)

        files = tuple(
            BuildFile(_path(root, path.as_posix()), archive, reason)
            for path, (archive, reason) in sorted(chosen.items())
        )
        if target == "sdist":
            return BuildPlan(root, target, f"{self.stem}.tar.gz", files, ("PKG-INFO",))
        generated = [f"{dist_info}/METADATA", f"{dist_info}/WHEEL"]
        metadata = self.project.metadata
        if metadata.scripts or metadata.gui_scripts or metadata.entry_points:
            generated.append(f"{dist_info}/entry_points.txt")
        generated.append(f"{dist_info}/RECORD")
        return BuildPlan(root, target, f"{self.stem}-py3-none-any.whl", files, tuple(generated))

    def _metadata(self) -> bytes:
        meta = self.project.metadata
        declared = self.project.config["project"]
        fields = [
            ("Metadata-Version", "2.4"),
            ("Name", meta.name),
            ("Version", meta.version),
            ("Summary", meta.description),
            ("Requires-Python", meta.requires_python),
            (
                "License-Expression",
                declared.get("license") if isinstance(declared.get("license"), str) else None,
            ),
        ]
        for field, key in (("Classifier", "classifiers"), ("Project-URL", "urls")):
            values = declared.get(key, ())
            if isinstance(values, Mapping):
                values = tuple(f"{label}, {url}" for label, url in values.items())
            fields.extend((field, value) for value in values)
        fields.extend(
            ("License-File", path.as_posix())
            for path, reason in self._special_files(self.project.root)
            if reason == "license file"
        )
        fields.extend(("Requires-Dist", dependency) for dependency in meta.dependencies)
        for extra, dependencies in meta.optional_dependencies.items():
            extra = re.sub(r"[-_.]+", "-", extra).lower()
            fields.append(("Provides-Extra", extra))
            for dependency in dependencies:
                requirement, separator, marker = dependency.partition(";")
                marker = f"({marker.strip()}) and " if separator else ""
                fields.append(
                    ("Requires-Dist", f"{requirement.strip()}; {marker}extra == '{extra}'")
                )
        readme = declared.get("readme")
        description = ""
        if isinstance(readme, str):
            description = (self.project.root / readme).read_text(encoding="utf-8")
            content_type = {".md": "text/markdown", ".rst": "text/x-rst"}.get(
                Path(readme).suffix, "text/plain"
            )
            fields.append(("Description-Content-Type", content_type))
        elif isinstance(readme, Mapping):
            if "file" in readme:
                description = (self.project.root / readme["file"]).read_text(encoding="utf-8")
            else:
                description = readme.get("text", "")
            fields.append(("Description-Content-Type", readme.get("content-type")))
        lines = []
        for field, value in fields:
            if value is not None:
                if "\n" in value or "\r" in value:
                    raise ValueError(f"{field} cannot contain a newline")
                lines.append(f"{field}: {value}")
        return ("\n".join(lines) + "\n\n" + description).encode()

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

    def _wheel(self, output, plan: BuildPlan) -> None:
        records = io.StringIO(newline="")
        record_writer = csv.writer(records, lineterminator="\n")
        generated = {
            "METADATA": self._metadata,
            "WHEEL": lambda: (
                b"Wheel-Version: 1.0\nGenerator: evok-build\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
            ),
            "entry_points.txt": self._entries,
        }
        with zipfile.ZipFile(output, "w") as archive:

            def write(name, data):
                info = zipfile.ZipInfo(name)
                info.create_system = 3
                info.external_attr = 0o100644 << 16
                archive.writestr(info, data, compress_type=zipfile.ZIP_DEFLATED)
                digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=")
                record_writer.writerow((name, "sha256=" + digest.decode(), len(data)))

            for entry in plan.files:
                write(entry.archive_path, (plan.project_root / entry.path).read_bytes())
            for name in plan.generated[:-1]:
                write(name, generated[name.rsplit("/", 1)[1]]())
            record = plan.generated[-1]
            record_writer.writerow((record, "", ""))
            archive.writestr(record, records.getvalue().encode())

    def _sdist(self, output, plan: BuildPlan) -> None:
        with (
            gzip.GzipFile(fileobj=output, filename="", mode="wb", mtime=0) as compressed,
            tarfile.open(fileobj=compressed, mode="w", format=tarfile.PAX_FORMAT) as archive,
        ):

            def write(name, data):
                info = tarfile.TarInfo(f"{self.stem}/{name}")
                info.size = len(data)
                archive.addfile(info, io.BytesIO(data))

            for entry in plan.files:
                write(entry.archive_path, (plan.project_root / entry.path).read_bytes())
            write("PKG-INFO", self._metadata())

    def execute(self, plan: BuildPlan, output_dir: Path | str | None = None) -> BuildArtifact:
        """Build the planned artifact and atomically install it in the output directory."""
        if plan != self.plan(plan.target):
            raise ValueError("Build plan does not match the current project file inventory")
        directory = (
            Path(output_dir).resolve() if output_dir is not None else plan.project_root / "dist"
        )
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / plan.filename
        with tempfile.NamedTemporaryFile(dir=directory, delete=False) as output:
            temporary = Path(output.name)
            try:
                if plan.target == "wheel":
                    self._wheel(output, plan)
                else:
                    self._sdist(output, plan)
                output.flush()
                with temporary.open("rb") as data:
                    digest = hashlib.file_digest(data, "sha256").hexdigest()
                output.close()
                temporary.chmod(0o644)
                temporary.replace(path)
            finally:
                temporary.unlink(missing_ok=True)
        return BuildArtifact(path, plan.target, digest)
