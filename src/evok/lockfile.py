"""Record and consume exact dependency selections for interpreter targets."""

from __future__ import annotations

import json
import os
import re
import sys
import tomllib
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from evok.dependency_groups import group_requirements, normalize_groups
from evok.editable_lock import EditableBuildLock
from evok.environment_integrity import verify
from evok.git_source import GitBuildSource, GitReference
from evok.index import (
    DirectoryBuildSource,
    LocalDirectorySource,
    LocalWheelFile,
    LocalWheelSource,
    SdistFile,
    SourceWheelFile,
    WheelFile,
    sdist_version,
)
from evok.install import EditableProject, InstallInputs, InstallPlan, _provision, _resolve_install
from evok.markers import marker_applies, marker_environment
from evok.metadata import PyPISimpleClient, _validate_index_url
from evok.pep440 import BitPackedVersion
from evok.project import Project
from evok.project_env import _ENV_NAME, ProjectEnvironments, environment_lease
from evok.project_files import project_mutex, replace_project_file
from evok.resolver import Requirement, ResolutionError, canonical_name
from evok.targets import LockedTarget, ResolutionTarget, TargetContext, TargetMismatch
from evok.wheel_tags import HostTags, WheelName
from evok.workspace import Workspace

LOCK_NAME = "evok.lock"
_TRANSACTION = ".evok-install-transaction.json"
_DIGEST = re.compile(r"[0-9a-f]{64}")
_TARGET_NAME = re.compile(r"[a-z0-9][a-z0-9_-]*")
_MATRIX_VERSION = 10
_PARTITION_PYTHON = re.compile(r"3\.(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*))?")
_PARTITION_MARKERS = {"python_version", "sys_platform", "platform_system", "os_name"}


def _wheel_record(wheel: WheelFile) -> dict:
    if isinstance(wheel, LocalWheelFile):
        return {
            "filename": wheel.filename,
            "path": wheel.source.path,
            "sha256": wheel.sha256,
            "metadata_sha256": wheel.metadata_sha256,
        }
    record = {key: value for key, value in asdict(wheel).items()
              if key not in {"direct", "index_url"} or value}
    if isinstance(wheel, SourceWheelFile) and isinstance(wheel.source, DirectoryBuildSource):
        del record["url"]
    return record


@dataclass(frozen=True)
class Lockfile:
    """An immutable snapshot of project requirements, target, and selected wheels."""

    dependencies: tuple[str, ...]
    requires_python: str | None
    target: LockedTarget | tuple[tuple[str, str], ...]
    index_url: str
    wheels: tuple[WheelFile, ...]
    groups: tuple[str, ...] = ()
    editables: tuple[EditableProject, ...] = ()

    def to_json(self) -> str:
        portable = isinstance(self.target, LockedTarget)
        version = 3 if portable else 2 if self.editables or self.groups else 1
        if any(isinstance(wheel, LocalWheelFile) for wheel in self.wheels):
            if not portable:
                raise ValueError("Local wheels require a portable lock target")
            version = 4
        if any(editable.build is not None for editable in self.editables):
            if not portable:
                raise ValueError("Declared editables require a portable lock target")
            version = 5
        if any(isinstance(wheel, SourceWheelFile) for wheel in self.wheels):
            if not portable:
                raise ValueError("Source distributions require a portable lock target")
            version = 6
        if any(editable.version is not None for editable in self.editables) or any(
            isinstance(wheel, SourceWheelFile) and isinstance(wheel.source, DirectoryBuildSource)
            for wheel in self.wheels
        ):
            version = 7
        if any(wheel.index_url for wheel in self.wheels) or any(
            editable.build and any(wheel.index_url for wheel in editable.build.build)
            for editable in self.editables
        ):
            if not portable:
                raise ValueError("Named indexes require a portable lock target")
            version = 8
        if any(isinstance(wheel, SourceWheelFile) and isinstance(wheel.source, GitBuildSource)
               for wheel in self.wheels):
            version = 9
        return (
            json.dumps(
                {
                    "version": version,
                    "project": {
                        "dependencies": list(self.dependencies),
                        "requires-python": self.requires_python,
                        **({"groups": list(self.groups)} if version >= 2 else {}),
                    },
                    "target": asdict(self.target) if portable else dict(self.target),
                    "index": self.index_url,
                    "wheels": [_wheel_record(wheel) for wheel in self.wheels],
                    **(
                        {"editables": [
                            {
                                **{key: value for key, value in asdict(editable).items()
                                   if key not in {"resolved_root", "build"} and value is not None},
                                **({"build": editable.build.record()} if editable.build else {}),
                            }
                            for editable in self.editables
                        ]}
                        if self.editables
                        else {}
                    ),
                },
                indent=2,
                sort_keys=True,
            )
            + "\n"
        )

    @classmethod
    def from_json(cls, text: str) -> Lockfile:
        return cls._from_record(json.loads(text))

    @classmethod
    def _from_record(cls, data: object) -> Lockfile:
        if not isinstance(data, dict) or "version" not in data:
            raise ValueError("Invalid Evok lockfile structure")
        version = data.get("version")
        if type(version) is not int or not 1 <= version <= 9:
            raise ValueError("Unsupported Evok lockfile version")
        keys = {"version", "project", "target", "index", "wheels"}
        if version >= 2 and "editables" in data:
            keys.add("editables")
        if set(data) != keys:
            raise ValueError("Invalid Evok lockfile structure")
        project = data["project"]
        fields = {"dependencies", "requires-python"}
        if version >= 2:
            fields.add("groups")
        if not isinstance(project, dict) or set(project) != fields:
            raise ValueError("Invalid project metadata in Evok lockfile")
        groups = project.get("groups", [])
        if (
            not isinstance(groups, list)
            or any(not isinstance(group, str) for group in groups)
            or tuple(groups) != normalize_groups(tuple(groups))
        ):
            raise ValueError("Invalid dependency groups in Evok lockfile")
        dependencies, requires_python = project["dependencies"], project["requires-python"]
        if not isinstance(dependencies, list) or any(
            not isinstance(dep, str) for dep in dependencies
        ):
            raise ValueError("Invalid dependency declarations in Evok lockfile")
        if requires_python is not None and not isinstance(requires_python, str):
            raise ValueError("Invalid Python requirement in Evok lockfile")
        target = _read_target(data["target"], version)
        if not isinstance(data["index"], str) or not isinstance(data["wheels"], list):
            raise TypeError("Invalid index or wheel list in Evok lockfile")
        index_url = PyPISimpleClient(data["index"]).index_url
        wheels = []
        distributions = set()
        for item in data["wheels"]:
            fields = {"filename", "url", "sha256", "metadata_sha256"}
            if not isinstance(item, dict):
                raise TypeError("Invalid wheel record in Evok lockfile")
            local_directory = (
                version >= 7 and isinstance(item.get("source"), dict) and "path" in item["source"]
            )
            git_source = (
                version >= 9 and isinstance(item.get("source"), dict) and "commit" in item["source"]
            )
            if version >= 6 and "source" in item:
                fields.update(("source", "build_requirements"))
            local_path = version >= 4 and "path" in item
            if local_path:
                fields = (fields - {"url"}) | {"path"}
            elif version >= 3 and item.get("direct") is True:
                fields.add("direct")
            if local_directory:
                fields.remove("url")
            if git_source and (local_path or local_directory or item.get("direct") is not True):
                raise ValueError("Invalid locked Git source record")
            if version >= 8 and "index_url" in item:
                if local_path or local_directory or item.get("direct") is True:
                    raise ValueError("Only indexed artifacts may record a named index URL")
                fields.add("index_url")
            if set(item) != fields:
                raise ValueError("Invalid wheel record in Evok lockfile")
            if any(
                not isinstance(value, str) for field, value in item.items()
                if field not in ("direct", "source", "build_requirements")
            ):
                raise ValueError("Wheel records must declare both SHA256 hashes")
            if "index_url" in fields and PyPISimpleClient(item["index_url"]).index_url != item["index_url"]:
                raise ValueError("Invalid named index URL in Evok lockfile")
            if local_path:
                path = item["path"]
                source = LocalWheelSource(Path(path).as_posix(), item["sha256"])
                if source.filename != item["filename"] or not _valid_local_path(path):
                    raise ValueError("Invalid local wheel source in Evok lockfile")
                wheel = LocalWheelFile(
                    item["filename"], "", item["sha256"], item["metadata_sha256"],
                    direct=True, source=source,
                )
            elif "source" in fields:
                source = item["source"]
                requirements = item["build_requirements"]
                source_fields = {"filename", "url", "sha256"}
                if local_directory:
                    source_fields = {"path", "sha256"}
                elif git_source:
                    source_fields = {"url", "commit", "sha256"}
                if (
                    not isinstance(source, dict)
                    or set(source) != source_fields
                    or any(not isinstance(value, str) for value in source.values())
                    or not _DIGEST.fullmatch(source["sha256"])
                    or not isinstance(requirements, list)
                    or any(
                        not isinstance(pair, list) or len(pair) != 2
                        or any(not isinstance(value, str) for value in pair)
                        or WheelName.parse(pair[0]) is None or not _DIGEST.fullmatch(pair[1])
                        for pair in requirements
                    )
                ):
                    raise ValueError("Invalid locked source distribution or build requirements")
                if local_directory:
                    if not _valid_local_path(source["path"]) or item.get("direct") is not True:
                        raise ValueError("Invalid locked local directory source")
                    selected_source = DirectoryBuildSource(Path(source["path"]).as_posix(), source["sha256"])
                    item = item | {"url": ""}
                else:
                    if source["url"] != item["url"]:
                        raise ValueError("Locked source URL differs from its wheel origin")
                    if git_source:
                        GitReference.parse(f"git+{source['url']}@{source['commit']}")
                        selected_source = GitBuildSource(**source)
                    else:
                        _validate_index_url(item["url"])
                        selected_source = SdistFile(**source)
                wheel = SourceWheelFile(**(item | {
                    "source": selected_source,
                    "build_requirements": tuple(tuple(pair) for pair in requirements),
                }))
            else:
                wheel = WheelFile(**item)
                _validate_index_url(wheel.url)
            filename = WheelName.parse(wheel.filename)
            if not filename or not (
                _DIGEST.fullmatch(wheel.sha256) and _DIGEST.fullmatch(wheel.metadata_sha256)
            ):
                raise ValueError("Invalid wheel filename or SHA256 in Evok lockfile")
            distribution = canonical_name(filename.distribution)
            if isinstance(wheel, SourceWheelFile) and isinstance(wheel.source, SdistFile) and (
                sdist_version(wheel.source.filename, distribution) != BitPackedVersion(filename.version)
            ):
                raise ValueError("Locked source and generated wheel identities differ")
            if distribution in distributions:
                raise ValueError(f"Duplicate wheel for {distribution} in Evok lockfile")
            distributions.add(distribution)
            wheels.append(wheel)
        local = data.get("editables", [])
        if not isinstance(local, list) or ("editables" in data and not local):
            raise ValueError("Invalid editable project list in Evok lockfile")
        editables = []
        paths = set()
        for item in local:
            if not isinstance(item, dict):
                raise TypeError("Invalid editable project in Evok lockfile")
            fields = {"name", "path", "sha256"}
            if version >= 5 and "build" in item:
                fields.add("build")
            external = version >= 7 and "version" in item and "build" in fields
            if external:
                fields.add("version")
            if set(item) != fields or any(
                not isinstance(value, str) for key, value in item.items() if key != "build"
            ):
                raise ValueError("Invalid editable project fields in Evok lockfile")
            parsed = (
                item | {"build": EditableBuildLock.read(item["build"], named=version >= 8)}
                if "build" in item else item
            )
            editable = EditableProject(**parsed)
            path = Path(editable.path)
            if (
                not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", editable.name)
                or not _DIGEST.fullmatch(editable.sha256)
                or (not external and (path.is_absolute() or ".." in path.parts))
                or not _valid_local_path(editable.path)
                or editable.name in distributions
                or path in paths
            ):
                raise ValueError("Invalid or duplicate editable project in Evok lockfile")
            editable = replace(editable, path=path.as_posix())
            if external:
                BitPackedVersion(editable.version)
            distributions.add(editable.name)
            paths.add(path)
            editables.append(editable)
        return cls(
            tuple(dependencies),
            requires_python,
            target,
            index_url,
            tuple(wheels),
            tuple(groups),
            tuple(editables),
        )

    def check(self, project: Project) -> None:
        """Check that the lock matches the selected project dependencies and target."""
        self._check_project(project)
        self._check_host()

    def _check_project(self, project: Project) -> InstallInputs:
        context = TargetContext(
            self.target.target
            if isinstance(self.target, LockedTarget)
            else ResolutionTarget.current()
        )
        inputs = InstallInputs.load(
            project, self.groups, context, index_url=self.index_url, recorded_editables=self.editables
        )
        if (
            self.requires_python != inputs.project.metadata.requires_python
            or self.editables != inputs.editables
            or not self._matches_requirements(inputs)
        ):
            raise ValueError("evok.lock is stale for this project; run ev lock")
        git_requirements = {
            requirement.name: GitReference.parse(requirement.url)
            for declaration in inputs.requirements if "git+" in declaration
            if (requirement := Requirement.for_current_environment(declaration, applies=context.applies))
            and requirement.url and requirement.url.startswith("git+")
        }
        for wheel in self.wheels:
            filename = WheelName.parse(wheel.filename)
            if filename is None:
                raise ValueError(f"Invalid locked wheel: {wheel.filename}")
            name = canonical_name(filename.distribution)
            forbidden = inputs.index_only if wheel.direct else inputs.unclaimed_members
            local_source = wheel.source if isinstance(wheel, LocalWheelFile) else None
            directory = (
                LocalDirectorySource(wheel.source.path) if isinstance(wheel, SourceWheelFile)
                and isinstance(wheel.source, DirectoryBuildSource) else None
            )
            if (
                name in forbidden or inputs.path_sources.get(name) != local_source
                or inputs.directory_sources.get(name) != directory
            ):
                raise ValueError(f"evok.lock has an incompatible source for {name}; run ev lock")
            expected_git = git_requirements.pop(name, None)
            if expected_git is not None and (
                not isinstance(wheel, SourceWheelFile) or not isinstance(wheel.source, GitBuildSource)
                or wheel.source.reference != expected_git
            ):
                raise ValueError(f"Locked Git source changed for {name}; run ev lock")
        if git_requirements:
            raise ValueError(f"Git sources are missing from evok.lock: {', '.join(sorted(git_requirements))}")
        return inputs

    def _check_host(self) -> None:
        if isinstance(self.target, LockedTarget):
            self.target.check_host()
        elif dict(self.target) != marker_environment():
            raise TargetMismatch("evok.lock targets a different interpreter or platform; run ev lock")

    def _host_wheel_names(self) -> tuple[WheelName, ...]:
        self._check_host()
        host = HostTags.current()
        filenames = []
        for wheel in self.wheels:
            filename = WheelName.parse(wheel.filename)
            if filename is None:
                raise ValueError(f"Invalid locked wheel filename: {wheel.filename}")
            if host.preference(filename.tags) is None:
                raise TargetMismatch(
                    f"Locked wheel is incompatible with this interpreter: {wheel.filename}"
                )
            filenames.append(filename)
        return tuple(filenames)

    def _matches_requirements(self, inputs: InstallInputs) -> bool:
        if self.dependencies == inputs.requirements:
            return True
        if any(editable.build is not None for editable in inputs.editables):
            return False

        # Evok 0.5.0 recorded base requirements twice for each project without
        # selected groups, plus an extra copy for the root of an ungrouped workspace.
        if not inputs.locals:
            return not self.groups and self.dependencies == inputs.requirements * 2
        root_requirements = (
            group_requirements(inputs.project, self.groups)
            if self.groups
            else inputs.project.metadata.dependencies
        )
        legacy_requirements = root_requirements + tuple(
            requirement
            for _, member in inputs.locals
            for requirement in member.metadata.dependencies * 2
        )
        return self.dependencies == legacy_requirements

    def install_plan(self, project: Project | Path | str) -> InstallPlan:
        root = environment_root(project)
        if not isinstance(project, Project):
            project = Project.load(root)
        inputs = self._check_project(project)
        selected = []
        for wheel, filename in zip(self.wheels, self._host_wheel_names(), strict=True):
            if isinstance(wheel, LocalWheelFile):
                name = canonical_name(filename.distribution)
                path = wheel.source.locate(root, name)
                wheel = replace(wheel, path=path, url=path.as_uri())
                wheel.download(PyPISimpleClient(self.index_url))
            elif isinstance(wheel, SourceWheelFile) and isinstance(wheel.source, DirectoryBuildSource):
                from evok.source_build import verify_directory

                name = canonical_name(filename.distribution)
                wheel = verify_directory(wheel, inputs.directory_sources[name], root, name)
            selected.append(wheel)
        return InstallPlan(root, self.index_url, Path(sys.executable), tuple(selected), inputs.editables)


@dataclass(frozen=True)
class LockMatrix:
    """Named exact selections for explicitly declared interpreter targets."""

    targets: tuple[tuple[str, Lockfile], ...]

    def __post_init__(self) -> None:
        _check_target_names([name for name, _ in self.targets])
        if any(not isinstance(lock.target, LockedTarget) for _, lock in self.targets):
            raise ValueError("A lock matrix requires explicit resolution targets")
        settings = {(lock.requires_python, lock.groups, lock.index_url) for _, lock in self.targets}
        if len(settings) != 1:
            raise ValueError("Lock targets must share Python requirements, groups, and index")
        object.__setattr__(self, "targets", tuple(sorted(self.targets)))

    def to_json(self) -> str:
        data = {
            "version": _MATRIX_VERSION,
            "targets": {name: json.loads(lock.to_json()) for name, lock in self.targets},
        }
        return json.dumps(data, indent=2, sort_keys=True) + "\n"

    @classmethod
    def _from_record(cls, data: dict) -> LockMatrix:
        if set(data) != {"version", "targets"} or not isinstance(data["targets"], dict):
            raise ValueError("Invalid Evok lock matrix structure")
        return cls(tuple(
            (name, Lockfile._from_record(record)) for name, record in data["targets"].items()
        ))

    def select(self, name: str | None) -> Lockfile:
        """Select a named entry or require a unique compatible entry for @host."""
        if name == "@host":
            compatible = {}
            for target, lock in self.targets:
                try:
                    lock._host_wheel_names()
                except TargetMismatch:
                    continue
                compatible[target] = lock
            if not compatible:
                raise ValueError("No lock target matches this interpreter and platform; run ev lock")
            if len(compatible) > 1:
                available = ", ".join(compatible)
                raise ValueError(f"Multiple lock targets match; select one with --lock-target ({available})")
            return next(iter(compatible.values()))

        choices = dict(self.targets)
        if name not in choices:
            available = ", ".join(choices)
            if name is None:
                raise ValueError(f"Select a lock target with --lock-target ({available})")
            raise ValueError(f"Unknown lock target {name!r}; available targets: {available}")
        return choices[name]


def read_lock_contents(text: str) -> Lockfile | LockMatrix:
    """Read a single-target lock or a named lock matrix."""
    data = json.loads(text)
    if isinstance(data, dict) and type(data.get("version")) is int and data["version"] == _MATRIX_VERSION:
        return LockMatrix._from_record(json.loads(text, object_pairs_hook=_unique_keys))
    return Lockfile._from_record(data)


def _unique_keys(pairs: list[tuple[str, object]]) -> dict:
    record = {}
    for key, value in pairs:
        if key in record:
            raise ValueError(f"Duplicate field in Evok lock matrix: {key!r}")
        record[key] = value
    return record


def _check_target_names(names: list[str]) -> None:
    if len(names) < 2 or len(names) != len(set(names)):
        raise ValueError("A lock matrix requires at least two distinct target names")
    if any(not _TARGET_NAME.fullmatch(name) for name in names):
        raise ValueError("Invalid lock target name")


def _valid_local_path(path: str) -> bool:
    if not path or "\x00" in path:
        return False
    normalized = os.path.normpath(path)
    return path in (normalized, Path(normalized).as_posix())


def _read_target(value, version: int) -> LockedTarget | tuple[tuple[str, str], ...]:
    if not isinstance(value, dict):
        raise TypeError("Invalid interpreter target in Evok lockfile")
    if version < 3:
        if any(not isinstance(marker, str) for marker in value.values()):
            raise ValueError("Invalid interpreter target in Evok lockfile")
        return tuple(sorted(value.items()))
    if set(value) != {"target", "markers", "python"} or not isinstance(value["target"], dict):
        raise ValueError("Invalid portable target in Evok lockfile")

    def checks(items, width):
        if not isinstance(items, list) or any(
            not isinstance(item, list)
            or len(item) != width
            or any(not isinstance(field, str) for field in item[:-1])
            or type(item[-1]) is not bool
            for item in items
        ):
            raise ValueError("Invalid portable target checks in Evok lockfile")
        keys = [tuple(item[:-1]) for item in items]
        if sorted(set(keys)) != keys:
            raise ValueError("Unsorted or duplicate portable target checks in Evok lockfile")
        return tuple(tuple(item) for item in items)

    return LockedTarget(
        ResolutionTarget(**value["target"]), checks(value["markers"], 3), checks(value["python"], 2)
    )


def plan_lock(
    project: Project | Path | str = ".",
    *,
    index_url: str = "https://pypi.org/simple/",
    groups: tuple[str, ...] = (),
    target: ResolutionTarget | None = None,
    snapshot: Lockfile | None = None,
) -> Lockfile:
    """Resolve once and record the exact installable artifacts without writing a file."""
    groups = normalize_groups(groups)
    context = TargetContext(target or ResolutionTarget.current())
    selected_index = snapshot.index_url if snapshot else index_url
    inputs = InstallInputs.load(project, groups, context, index_url=selected_index)
    plan = _resolve_install(
        inputs,
        selected_index,
        context,
        locked_wheels=snapshot.wheels if snapshot else None,
    )
    return Lockfile(
        inputs.requirements,
        inputs.project.metadata.requires_python,
        LockedTarget.from_context(context),
        plan.index_url,
        plan.wheels,
        groups,
        plan.editables,
    )


def plan_lock_matrix(
    project: Project | Path | str,
    targets: dict[str, ResolutionTarget],
    *,
    index_url: str = "https://pypi.org/simple/",
    groups: tuple[str, ...] = (),
) -> LockMatrix:
    """Resolve each named target independently with the same project inputs."""
    _check_target_names(list(targets))
    selections = []
    for name, target in sorted(targets.items()):
        try:
            snapshot = plan_lock(project, index_url=index_url, groups=groups, target=target)
        except ResolutionError as error:
            raise ResolutionError(f"Lock target {name!r}: {error}") from error
        except ValueError as error:
            raise ValueError(f"Lock target {name!r}: {error}") from error
        selections.append((name, snapshot))
    return LockMatrix(tuple(selections))


def load_lock_targets(path: Path) -> dict[str, ResolutionTarget]:
    """Read the declared targets from a TOML manifest."""
    with path.open("rb") as stream:
        data = tomllib.load(stream)
    if set(data) == {"matrix", "platforms", "partitions"}:
        return _expand_lock_partitions(data)
    if set(data) != {"targets"} or not isinstance(data["targets"], dict):
        raise ValueError("Expected [targets] or [matrix], [platforms] and [partitions]")
    targets = {}
    for name, fields in data["targets"].items():
        if not isinstance(fields, dict):
            raise TypeError(f"Expected a table for lock target {name!r}")
        try:
            targets[name] = ResolutionTarget(**({"implementation": "cpython"} | fields))
        except (TypeError, ValueError) as error:
            raise ValueError(f"Invalid lock target {name!r}: {error}") from error
    return targets


def _expand_lock_partitions(data: dict) -> dict[str, ResolutionTarget]:
    matrix, platforms, partitions = (data[key] for key in ("matrix", "platforms", "partitions"))
    if not all(isinstance(table, dict) and table for table in (matrix, platforms, partitions)):
        raise ValueError("Partitioned lock manifests require nonempty matrix, platforms and partitions tables")
    versions = matrix.get("python")
    if set(matrix) != {"python"} or not isinstance(versions, list) or not versions or any(
        not isinstance(version, str) or not _PARTITION_PYTHON.fullmatch(version) for version in versions
    ):
        raise ValueError("Matrix Python must list stable versions, with optional patch versions")
    minors = [version.split(".")[1] for version in versions]
    if len(set(minors)) != len(versions):
        raise ValueError("Matrix Python must specify one version per Python minor")
    if any(not _TARGET_NAME.fullmatch(label) for label in (*platforms, *partitions)):
        raise ValueError("Invalid platform or partition name")
    if any(not isinstance(marker, str) or not marker.strip() for marker in partitions.values()):
        raise ValueError("Each lock partition needs a nonempty marker")

    targets = {}
    used = set()
    for python, minor in zip(versions, minors, strict=True):
        seen_abis = set()
        for platform, fields in sorted(platforms.items()):
            if not isinstance(fields, dict) or "python" in fields:
                raise ValueError(f"Invalid settings for matrix platform {platform!r}")
            try:
                target = ResolutionTarget(
                    python=python, **({"implementation": "cpython"} | fields),
                )
            except (TypeError, ValueError) as error:
                raise ValueError(f"Invalid matrix platform {platform!r}: {error}") from error
            abi = replace(target.tags, platform_version=None)
            if abi in seen_abis:
                raise ValueError(f"Duplicate platform ABI for matrix platform {platform!r}")
            seen_abis.add(abi)
            environment = {
                name: value for name, value in target.markers().items() if name in _PARTITION_MARKERS
            }
            matches = []
            for name, marker in sorted(partitions.items()):
                try:
                    if marker_applies(marker, environment):
                        matches.append(name)
                except ValueError as error:
                    raise ValueError(f"Invalid lock partition {name!r}: {error}") from error
            cell = f"{platform}-py3_{minor}"
            if len(matches) != 1:
                if matches:
                    raise ValueError(f"Overlapping lock partitions for {cell}: {', '.join(matches)}")
                raise ValueError(f"No lock partition covers {cell}")
            name, = matches
            used.add(name)
            label = f"{name}-{cell}"
            if label in targets:
                raise ValueError(f"Duplicate generated lock target {label!r}")
            targets[label] = target
    if unused := partitions.keys() - used:
        raise ValueError(f"Lock partitions cover no targets: {', '.join(sorted(unused))}")
    _check_target_names(list(targets))
    return targets


def environment_root(project: Project | Path | str) -> Path:
    path = project.root if isinstance(project, Project) else Path(project).resolve()
    workspace = Workspace.discover(path)
    return workspace.root if workspace is not None else path


def write_lock(project: Project | Path | str, lock: Lockfile | LockMatrix) -> Path:
    root = environment_root(project)
    with project_mutex(root):
        _recover_transaction(ProjectEnvironments(root))
        selected_project = Project.load(root)
        snapshots = (lock,) if isinstance(lock, Lockfile) else tuple(
            target for _, target in lock.targets
        )
        for snapshot in snapshots:
            snapshot._check_project(selected_project)
            if not isinstance(snapshot.target, LockedTarget):
                snapshot._check_host()
        return _write_lock(root, lock)


def _write_lock(root: Path, lock: Lockfile | LockMatrix) -> Path:
    path = root / LOCK_NAME
    contents = lock.to_json().encode()
    if not path.exists() or path.read_bytes() != contents:
        replace_project_file(path, contents)
    return path


def plan_sync(project: Project | Path | str = ".", *, lock_target: str | None = None) -> InstallPlan:
    """Turn a fresh lock into an install plan without contacting a package index."""
    root = environment_root(project)
    with project_mutex(root):
        return _read_sync_plan(root, lock_target)


def _read_sync_plan(root: Path, lock_target: str | None) -> InstallPlan:
    transaction = root / ".evok" / _TRANSACTION
    if transaction.exists() or transaction.is_symlink():
        raise ValueError("Interrupted installation; run ev sync to recover it")
    return _read_lock(root, lock_target).install_plan(root)


def verify_active_environment(
    project: Project | Path | str = ".", *, lock_target: str | None = None,
) -> Path:
    """Return the active environment path after verifying it against the current lock."""
    store = ProjectEnvironments(environment_root(project))
    with project_mutex(store.root):
        plan = _read_sync_plan(store.root, lock_target)
        active = store.active()
        if active is None:
            raise ValueError("No active Evok environment; run ev sync")
        environment = store._read(active)
        if environment is None or environment.identity != plan.identity:
            raise ValueError("Active environment does not match evok.lock; run ev sync")
        if not verify(active, environment.integrity, require_layout=True):
            raise ValueError("Active environment has damaged files or an old receipt; run ev sync")
        return active


def select_lock(text: str, lock_target: str | None = None) -> Lockfile:
    """Read the exact selection requested by a consumer of a lockfile."""
    lock = read_lock_contents(text)
    if isinstance(lock, LockMatrix):
        return lock.select(lock_target)
    if lock_target is not None:
        raise ValueError("--lock-target requires a lock matrix")
    return lock


def _read_lock(root: Path, lock_target: str | None = None) -> Lockfile:
    try:
        text = (root / LOCK_NAME).read_text(encoding="utf-8")
    except FileNotFoundError as error:
        raise ValueError("evok.lock is missing; run ev lock") from error
    return select_lock(text, lock_target)


def _lock_bytes(path: Path) -> bytes | None:
    if path.is_symlink():
        raise ValueError(f"Refusing to read a symbolic link at {path}")
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _apply_transaction(store: ProjectEnvironments, lock: Lockfile, environment: Path) -> None:
    lock_path = store.root / LOCK_NAME
    previous_lock = _lock_bytes(lock_path)
    if previous_lock == lock.to_json().encode():
        store._activate(environment)
        return
    active = store.active()
    transaction = store.state / _TRANSACTION
    contents = {
        "lock": lock.to_json(),
        "previous_lock": previous_lock.hex() if previous_lock is not None else None,
        "environment": environment.name,
        "previous_environment": active.name if active is not None else None,
    }
    replace_project_file(transaction, json.dumps(contents).encode())
    _write_lock(store.root, lock)
    store._activate(environment)
    transaction.unlink()


def _recover_transaction(store: ProjectEnvironments) -> None:
    transaction = store.state / _TRANSACTION
    data = _lock_bytes(transaction)
    if data is None:
        return
    snapshot = json.loads(data)
    updated = Lockfile.from_json(snapshot["lock"])
    destination = snapshot["environment"]
    previous = snapshot["previous_environment"]
    if not _ENV_NAME.fullmatch(destination) or (
        previous is not None and not _ENV_NAME.fullmatch(previous)
    ):
        raise ValueError("Invalid environment name in interrupted installation")
    old = snapshot["previous_lock"]
    previous_lock = bytes.fromhex(old) if old is not None else None
    lock_path = store.root / LOCK_NAME
    current = _lock_bytes(lock_path)
    if current not in {previous_lock, updated.to_json().encode()}:
        raise ValueError("evok.lock was changed during an interrupted installation")

    environment = store.state / destination
    receipt = store._read(environment)
    if receipt is not None and verify(environment, receipt.integrity):
        _write_lock(store.root, updated)
        store._activate(environment)
    else:
        if previous_lock is None:
            lock_path.unlink(missing_ok=True)
        elif current != previous_lock:
            replace_project_file(lock_path, previous_lock)
        if store.active() == environment:
            previous_path = store.state / previous if previous is not None else None
            if previous_path is not None and store._can_activate(previous_path):
                store._switch(previous_path)
            else:
                store.link.unlink()
    transaction.unlink()


@contextmanager
def locked_environment(
    project: Path | str, *, update: Lockfile | None = None, lock_target: str | None = None,
):
    """Prepare and retain the exact environment used while executing a locked plan."""
    store = ProjectEnvironments(environment_root(project))
    with ExitStack() as stack:
        with project_mutex(store.root):
            _recover_transaction(store)
            if update is None:
                plan = _read_lock(store.root, lock_target).install_plan(store.root)
            else:
                plan = update.install_plan(Project.load(store.root))
            environment = _provision(plan, store)
            if update is None:
                store._activate(environment)
            else:
                _apply_transaction(store, update, environment)
            stack.enter_context(environment_lease(environment))
        yield plan, environment
