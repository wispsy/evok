"""Run a declared PEP 517 backend in a disposable Evok environment."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import sysconfig
import tarfile
import tempfile
import venv
import zipfile
from dataclasses import asdict, dataclass, replace
from pathlib import Path, PurePosixPath
from typing import BinaryIO

from evok.editable_lock import EditableBuildLock
from evok.environment_integrity import RECEIPT_NAME
from evok.filesystem import is_redirect, validate_windows_component
from evok.index import (
    LocalDirectorySource,
    LocalWheelSource,
    WheelCandidate,
    WheelFile,
    _wheel_metadata,
)
from evok.install import (
    InstallInputs,
    _index_only,
    _index_sources,
    _resolve_install,
    execute_install,
)
from evok.metadata import PyPISimpleClient, parse_metadata_bytes
from evok.pep440 import BitPackedVersion
from evok.project import Project
from evok.project_files import project_mutex
from evok.resolver import CandidateUnavailable, InMemoryProvider, Resolver, canonical_name
from evok.targets import ResolutionTarget, TargetContext
from evok.venv_paths import python_path, scripts_path
from evok.wheel_install import WheelInstallPlan, execute_wheel_install, plan_wheel_install
from evok.workspace import Workspace, declared_indexes, declared_sources


class BuildError(ValueError):
    """The declared backend or its output failed qualification."""


@dataclass(frozen=True)
class DeclaredArtifact:
    target: str
    path: Path
    sha256: str
    requirements: tuple[tuple[str, str], ...]
    metadata_prepared: bool
    input_sha256: str | None = None
    cache: str = "disabled"
    workspace_requirements: tuple[WorkspaceBuildRequirement, ...] = ()
    bootstrap_requirements: tuple[tuple[str, str], ...] | None = None
    source_files: tuple[tuple[str, str], ...] | None = None


@dataclass(frozen=True)
class WorkspaceBuildRequirement:
    name: str
    path: str
    pyproject_sha256: str
    filename: str
    sha256: str
    requirements: tuple[tuple[str, str], ...]
    workspace_requirements: tuple[WorkspaceBuildRequirement, ...]


@dataclass(frozen=True)
class BuildReceipt:
    backend: str
    pyproject_sha256: str
    python: str
    implementation: str
    platform: str
    config_keys: tuple[str, ...]
    artifacts: tuple[DeclaredArtifact, ...]
    backend_paths: tuple[str, ...] | None = None

    def to_json(self) -> str:
        """Serialize a success receipt with portable artifact identities."""
        data = asdict(self)
        if self.backend_paths is None:
            del data["backend_paths"]
        for item in data["artifacts"]:
            item["filename"] = item.pop("path").name
            if not item["workspace_requirements"]:
                del item["workspace_requirements"]
            for key in ("bootstrap_requirements", "source_files"):
                if item[key] is None:
                    del item[key]
        cache = "enabled" if any(item.cache != "disabled" for item in self.artifacts) else "disabled"
        return (
            json.dumps(
                {"schema": 1, "cache": cache, "outcome": "verified", **data},
                indent=2,
                sort_keys=True,
            )
            + "\n"
        )


def _hook(
    project: Project,
    environment: Path,
    state: Path,
    backend_path: tuple[Path, ...],
    hook: str,
    *,
    optional: bool = False,
    **arguments,
):
    request, result = (state / filename for filename in ("request.json", "result.json"))
    result.unlink(missing_ok=True)
    request.write_text(
        json.dumps(
            {
                "backend": project.build_system.backend,
                "backend_path": list(map(str, backend_path)),
                "hook": hook,
                "arguments": arguments,
            }
        ),
        encoding="utf-8",
    )
    scripts = scripts_path(environment)
    variables = {key: value for key, value in os.environ.items() if not key.startswith("PYTHON")}
    inherited = variables.get("VIRTUAL_ENV")
    excluded = {scripts_path(Path(sys.prefix))} if sys.prefix != sys.base_prefix else set()
    if inherited:
        excluded.add(scripts_path(Path(inherited)))
    path = [
        entry
        for entry in variables.get("PATH", os.defpath).split(os.pathsep)
        if entry and Path(entry).is_absolute() and Path(entry) not in excluded
    ]
    variables.update(
        PATH=os.pathsep.join((str(scripts), *path)),
        VIRTUAL_ENV=str(environment),
        PYTHONNOUSERSITE="1",
    )
    command = [
        str(python_path(environment)),
        "-I",
        str(Path(__file__).with_name("_build_worker.py").resolve()),
        str(request),
        str(result),
    ]
    if os.name == "nt":
        from evok._windows import wait_for_build

        status = wait_for_build(command, cwd=project.root, env=variables, timeout=600)
    else:
        with subprocess.Popen(
            command, cwd=project.root, env=variables, stdin=subprocess.DEVNULL, start_new_session=True
        ) as process:
            try:
                status = process.wait(timeout=600)
            except BaseException:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                raise
    if status:
        raise BuildError(f"{project.build_system.backend} {hook} exited with status {status}")
    try:
        response = json.loads(result.read_bytes())
        implemented, value = response["implemented"], response["value"]
    except (OSError, ValueError, TypeError, KeyError) as error:
        raise BuildError(f"{hook} returned an invalid response") from error
    if not implemented:
        if optional:
            return False, None
        raise BuildError(f"{project.build_system.backend} does not implement {hook}")
    return True, value


@dataclass(frozen=True, kw_only=True)
class _WorkspaceBuildWheel(WheelFile):
    artifact_path: Path
    source: WorkspaceBuildRequirement

    def download(self, client: PyPISimpleClient) -> bytes:
        content = self.artifact_path.read_bytes()
        if hashlib.sha256(content).hexdigest() != self.sha256:
            raise BuildError(f"Workspace build requirement changed: {self.filename}")
        return content


class _WorkspaceBuilds:
    def __init__(self, project: Project, state: Path, index_url: str):
        self.workspace = Workspace.discover(project.root)
        self.state = state
        self.index_url = index_url
        self.built: dict[str, _WorkspaceBuildWheel] = {}

    def candidate(self, name: str, context: TargetContext, chain: tuple[str, ...]) -> WheelCandidate:
        assert self.workspace is not None
        project = self.workspace.projects[name]
        if name in chain:
            raise BuildError(f"Workspace build dependency cycle: {' -> '.join((*chain, name))}")
        requires_python = project.metadata.requires_python
        if requires_python and not context.allows_python(requires_python):
            raise CandidateUnavailable(f"{name} requires Python {requires_python}")
        if name not in self.built:
            project, _, backend_path = _load_backend(project.root)
            manifest = project.root / "pyproject.toml"
            configuration = hashlib.sha256(manifest.read_bytes()).hexdigest()
            artifact, *_ = _build(
                project, self.state / name, self.index_url, backend_path, "wheel", None,
                self, (*chain, name),
            )
            if hashlib.sha256(manifest.read_bytes()).hexdigest() != configuration:
                raise BuildError(f"Workspace build requirement configuration changed: {name}")
            filename = artifact.path.name
            source = WorkspaceBuildRequirement(
                name, project.root.relative_to(self.workspace.root).as_posix(),
                configuration, filename, artifact.sha256, artifact.requirements,
                artifact.workspace_requirements,
            )
            self.built[name] = _WorkspaceBuildWheel(
                filename, artifact.path.as_uri(), artifact.sha256,
                artifact_path=artifact.path, source=source,
            )
        assert project.version is not None
        return WheelCandidate(
            name, BitPackedVersion(project.version), wheel=self.built[name],
            _client=PyPISimpleClient(self.index_url), _context=context, use_archive=True,
        )


def _build_inputs(
    project: Project, requirements: tuple[str, ...], workspace: Workspace | None, *,
    locked: bool = False,
) -> InstallInputs:
    sources = workspace.sources if workspace else declared_sources(project, {})
    return InstallInputs(
        project,
        requirements,
        index_only=_index_only(sources),
        unclaimed_members=(
            frozenset(workspace.projects) - workspace.sources.keys() - workspace.local_names
            if workspace
            else frozenset()
        ),
        workspace_build_sources=workspace.local_names if workspace else frozenset(),
        path_sources={
            name: source for name, source in sources.items() if isinstance(source, LocalWheelSource)
        },
        directory_sources={
            name: source for name, source in sources.items() if isinstance(source, LocalDirectorySource)
        },
        source_root=workspace.root if workspace else project.root,
        indexes={} if locked else declared_indexes(workspace.root_project if workspace else project),
        index_sources={} if locked else _index_sources(sources),
    )


def _environment(
    project: Project,
    state: Path,
    index_url: str,
    requirements: tuple[str, ...],
    workspace_builds: _WorkspaceBuilds,
    chain: tuple[str, ...],
    previous: tuple[WheelFile, ...] | None = None,
    *,
    locked: bool = False,
):
    manifest = state / "pyproject.toml"
    manifest.write_text('[project]\nname = "build-environment"\n', encoding="utf-8")
    inputs = replace(
        _build_inputs(project, requirements, workspace_builds.workspace, locked=locked),
        project=Project.load(state),
    )
    context = TargetContext(ResolutionTarget.current())
    plan = _resolve_install(
        inputs, index_url, context,
        tuple(wheel for wheel in previous if not isinstance(wheel, _WorkspaceBuildWheel))
        if previous is not None else None,
        allow_new_wheels=previous is not None and not locked,
        build_candidate=lambda name: workspace_builds.candidate(name, context, chain),
    )
    return execute_install(plan).resolve(), plan.wheels


def _output(directory: Path, name: object, suffix: str, *, is_directory: bool = False) -> Path:
    if (
        not isinstance(name, str)
        or not name.endswith(suffix)
        or name in {".", ".."}
        or Path(name).name != name
        or "\\" in name
    ):
        raise BuildError(f"Backend must return an output basename ending in {suffix}")
    if os.name == "nt":
        validate_windows_component(name)
    path = directory / name
    if is_redirect(path) or not (path.is_dir() if is_directory else path.is_file()):
        raise BuildError(f"Backend did not produce {name}")
    return path


def _sdist_metadata(
    path: Path, *, stream: BinaryIO | None = None, source_files: dict[str, str] | None = None,
) -> bytes:
    root = path.name.removesuffix(".tar.gz")
    with tarfile.open(path, "r:gz", fileobj=stream) as archive:
        paths = set()
        for member in archive:
            name = PurePosixPath(member.name)
            if (
                name.is_absolute()
                or ".." in name.parts
                or not name.parts
                or name.parts[0] != root
                or name in paths
                or not (member.isfile() or member.isdir())
                or member.isfile() and len(name.parts) == 1
            ):
                raise BuildError(f"Unsupported source distribution member: {member.name!r}")
            paths.add(name)
            if source_files is not None and member.isfile():
                with archive.extractfile(member) as contents:
                    source_files[PurePosixPath(*name.parts[1:]).as_posix()] = hashlib.file_digest(
                        contents, "sha256"
                    ).hexdigest()
        metadata = archive.getmember(f"{root}/PKG-INFO")
        project = archive.getmember(f"{root}/pyproject.toml")
        if not metadata.isfile() or not project.isfile() or metadata.size > 4 * 1024 * 1024:
            raise BuildError("Invalid metadata in source distribution")
        with archive.extractfile(metadata) as contents:
            return contents.read()


def _build(
    project: Project,
    state: Path,
    index_url: str,
    backend_path: tuple[Path, ...],
    target: str,
    config_settings: dict | None,
    workspace_builds: _WorkspaceBuilds,
    chain: tuple[str, ...],
    editable_lock: EditableBuildLock | None = None,
    *,
    verified_wheels: tuple[WheelFile, ...] | None = None,
):
    state.mkdir(parents=True)
    bootstrap = project.build_system.requires
    environment, wheels = _environment(
        project, state, index_url, bootstrap, workspace_builds, chain,
        editable_lock.bootstrap if editable_lock is not None else verified_wheels,
        locked=editable_lock is not None or verified_wheels is not None,
    )
    bootstrap_wheels = wheels
    has_requirements, additions = _hook(
        project,
        environment,
        state,
        backend_path,
        f"get_requires_for_build_{target}",
        optional=True,
        config_settings=config_settings,
    )
    if has_requirements:
        if not isinstance(additions, list) or not all(
            isinstance(value, str) for value in additions
        ):
            raise BuildError("Backend build requirements must be a list of strings")
        if additions:
            if verified_wheels is not None:
                raise BuildError("Qualified backend requested unexpected build dependencies")
            environment, wheels = _environment(
                project, state, index_url, (*bootstrap, *additions), workspace_builds, chain,
                editable_lock.build if editable_lock is not None else wheels,
                locked=editable_lock is not None,
            )

    output = state / "artifacts"
    output.mkdir()
    arguments = {"config_settings": config_settings}
    prepared = None
    if target != "sdist":
        metadata_dir = state / "metadata"
        metadata_dir.mkdir()
        has_metadata, name = _hook(
            project,
            environment,
            state,
            backend_path,
            f"prepare_metadata_for_build_{target}",
            optional=True,
            metadata_directory=str(metadata_dir),
            **arguments,
        )
        if has_metadata:
            metadata = _output(metadata_dir, name, ".dist-info", is_directory=True)
            prepared = _output(metadata, "METADATA", "METADATA").read_bytes()
            arguments["metadata_directory"] = str(metadata)
    arguments["sdist_directory" if target == "sdist" else "wheel_directory"] = str(output)
    _, name = _hook(project, environment, state, backend_path, f"build_{target}", **arguments)
    path = _output(output, name, ".tar.gz" if target == "sdist" else ".whl")
    source_files = None
    try:
        if target != "sdist":
            content = path.read_bytes()
            plan_wheel_install(environment, path.name, content)
            raw_metadata = _wheel_metadata(content)
            if prepared is not None and project.build_system.backend in {"flit_core.buildapi", "hatchling.build"}:
                # These backends write prepared metadata in text mode and wheel metadata in memory.
                prepared = prepared.replace(b"\r\n", b"\n")
            if prepared is not None and raw_metadata != prepared:
                raise BuildError("Wheel METADATA differs from prepared metadata")
        else:
            source_files = {}
            raw_metadata = _sdist_metadata(path, source_files=source_files)
    except (KeyError, tarfile.TarError, zipfile.BadZipFile) as error:
        raise BuildError(f"Invalid {target} returned by the backend: {path.name}") from error
    metadata = parse_metadata_bytes(raw_metadata)
    identity = (canonical_name(metadata.name), BitPackedVersion(metadata.version))
    if target == "sdist":
        distribution, separator, version = path.name.removesuffix(".tar.gz").rpartition("-")
        if not separator or (canonical_name(distribution), BitPackedVersion(version)) != identity:
            raise BuildError("Source distribution filename differs from its metadata")
    if not identity[0] or (project.name and identity[0] != canonical_name(project.name)):
        raise BuildError(f"{target} distribution name differs from the project")
    if project.version and identity[1] != BitPackedVersion(project.version):
        raise BuildError(f"{target} version differs from the project")
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    artifact = DeclaredArtifact(
        target,
        path,
        digest,
        tuple((wheel.filename, wheel.sha256) for wheel in wheels),
        prepared is not None,
        workspace_requirements=tuple(
            wheel.source for wheel in wheels if isinstance(wheel, _WorkspaceBuildWheel)
        ),
        bootstrap_requirements=tuple((wheel.filename, wheel.sha256) for wheel in bootstrap_wheels),
        source_files=tuple(sorted(source_files.items())) if source_files is not None else None,
    )
    return artifact, identity, bootstrap_wheels, wheels


def _load_backend(directory: Path | str) -> tuple[Project, str, tuple[Path, ...]]:
    project = Project.load(directory)
    backend = project.build_system.backend
    if not backend or "requires" not in project.config.get("build-system", {}):
        raise BuildError("Declared builds require build-system.requires and build-backend")
    backend_path = []
    for value in project.build_system.backend_path:
        relative = Path(value)
        path = (project.root / relative).resolve()
        if relative.is_absolute() or not path.is_relative_to(project.root) or not path.is_dir():
            raise BuildError("backend-path must name directories within the project")
        backend_path.append(path)
    return project, backend, tuple(backend_path)


def preview_declared(
    directory: Path | str, dist: Path, *, config_keys: tuple[str, ...] = ()
) -> str:
    """Describe the declared build without importing the backend or resolving dependencies."""
    project, backend, backend_path = _load_backend(directory)
    return "\n".join((
        f"Declared backend: {backend}",
        f"Source: {project.root}",
        f"Would build wheel and sdist into: {dist}",
        f"Backend path: {', '.join(path.relative_to(project.root).as_posix() for path in backend_path) or '(default)'}",
        f"Declared build requirements: {len(project.build_system.requires)}",
        f"Config keys: {', '.join(config_keys) or '(none)'}",
        "Artifact names, additional requirements, and included files are determined by the backend during execution.",
    ))


def build_declared(
    directory: Path | str,
    dist: Path | str,
    *,
    index_url: str = "https://pypi.org/simple/",
    config_settings: dict | None = None,
) -> BuildReceipt:
    """Build and verify a declared wheel and sdist in separate build environments."""
    project, backend, backend_path = _load_backend(directory)
    configuration = hashlib.sha256((project.root / "pyproject.toml").read_bytes()).hexdigest()
    destination = Path(dist).resolve()
    with tempfile.TemporaryDirectory(prefix="evok-declared-") as temporary:
        state = Path(temporary).resolve()
        workspace_builds = _WorkspaceBuilds(project, state / "workspace", index_url)
        chain = (canonical_name(project.name),) if project.name else ()
        artifacts, identities = zip(
            *(
                _build(
                    project, state / target, index_url, backend_path, target, config_settings,
                    workspace_builds, chain,
                )[:2]
                for target in ("wheel", "sdist")
            ),
            strict=True,
        )
        if identities[0] != identities[1]:
            raise BuildError("Wheel and source distribution declare different identities")
        if hashlib.sha256((project.root / "pyproject.toml").read_bytes()).hexdigest() != configuration:
            raise BuildError("Project manifest changed while building declared artifacts")
        published = _publish_artifacts(artifacts, destination)
    return BuildReceipt(
        backend,
        configuration,
        sys.version.split()[0],
        sys.implementation.name,
        sysconfig.get_platform(),
        tuple(sorted(config_settings or {})),
        published,
        tuple(path.relative_to(project.root).as_posix() for path in backend_path),
    )


def _publish_artifacts(
    artifacts: tuple[DeclaredArtifact, ...], destination: Path,
) -> tuple[DeclaredArtifact, ...]:
    destination.mkdir(parents=True, exist_ok=True)
    for artifact in artifacts:
        existing = destination / artifact.path.name
        if existing.is_symlink() or existing.is_dir():
            raise BuildError(f"Cannot replace existing build destination {existing.name}")
    with tempfile.TemporaryDirectory(prefix=".evok-build-", dir=destination) as landing:
        copies = [Path(shutil.copy2(artifact.path, landing)) for artifact in artifacts]
        return tuple(
            replace(artifact, path=copy.replace(destination / copy.name))
            for artifact, copy in zip(artifacts, copies, strict=True)
        )


def build_locked_editable(
    directory: Path,
    index_url: str,
    expected: EditableBuildLock | None = None,
) -> tuple[str, bytes, EditableBuildLock]:
    """Resolve editable metadata or rebuild it against a locked build selection."""
    project, _, backend_path = _load_backend(directory)
    with tempfile.TemporaryDirectory(prefix="evok-locked-editable-") as temporary:
        state = Path(temporary).resolve()
        artifact, _, bootstrap, wheels = _build(
            project, state / "editable", index_url, backend_path, "editable", None,
            _WorkspaceBuilds(project, state / "workspace", index_url),
            (canonical_name(project.name),) if project.name else (), expected,
        )
        if any(type(wheel) is not WheelFile or wheel.direct for wheel in wheels):
            raise BuildError("Locked declared editables require index wheels as build dependencies")
        content = artifact.path.read_bytes()
        raw = _wheel_metadata(content)
        metadata = parse_metadata_bytes(raw)
        selected = EditableBuildLock(
            hashlib.sha256(raw).hexdigest(), tuple(metadata.requires_dist),
            tuple(metadata.provides_extra), metadata.requires_python, bootstrap, wheels,
        )
        if expected is not None and selected != expected:
            raise BuildError("Editable build inputs or metadata changed; run ev lock")
        return artifact.path.name, content, selected


def install_declared_editable(
    directory: Path | str,
    environment: Path | str,
    *,
    index_url: str = "https://pypi.org/simple/",
    config_settings: dict | None = None,
) -> WheelInstallPlan:
    """Install a PEP 660 wheel into a prepared virtual environment and discard the wheel."""
    project, _, backend_path = _load_backend(directory)
    target = Path(environment).resolve()
    python = python_path(target)
    venv_config = target / "pyvenv.cfg"
    if (
        not venv_config.is_file() or not python.is_file()
        or (os.name != "nt" and python.resolve() != Path(sys.executable).resolve())
    ):
        raise BuildError("Editable installation requires an environment for this interpreter")
    if (target / RECEIPT_NAME).exists() or (target / RECEIPT_NAME).is_symlink():
        raise BuildError("Editable hooks require a separately prepared virtual environment")
    lines = venv_config.read_text(encoding="utf-8").splitlines()
    options = {
        name.strip(): value.strip().lower()
        for name, separator, value in (line.partition("=") for line in lines)
        if separator
    }
    if options.get("include-system-site-packages") != "false":
        raise BuildError("Editable hooks require an environment without system site packages")

    with tempfile.TemporaryDirectory(prefix="evok-editable-hook-") as temporary:
        state = Path(temporary).resolve()
        if os.name == "nt":
            trusted = state / "interpreter"
            venv.EnvBuilder().create(trusted)
            if (
                is_redirect(python) or is_redirect(python.parent) or is_redirect(venv_config)
                or Path(options.get("home", "")) != Path(sys._base_executable).parent
                or python.read_bytes() != python_path(trusted).read_bytes()
            ):
                raise BuildError("Editable installation requires an environment for this interpreter")
        artifact, *_ = _build(
            project,
            state / "editable",
            index_url,
            backend_path,
            "editable",
            config_settings,
            _WorkspaceBuilds(project, state / "workspace", index_url),
            (canonical_name(project.name),) if project.name else (),
        )
        content = artifact.path.read_bytes()
        metadata = parse_metadata_bytes(_wheel_metadata(content))
        context = TargetContext(ResolutionTarget.current())
        if metadata.requires_python and not context.allows_python(metadata.requires_python):
            raise BuildError("Editable metadata requires a different Python version")
        with project_mutex(target):
            installed = subprocess.check_output(
                [
                    str(python),
                    "-I",
                    "-c",
                    (
                        "import importlib.metadata as m, json;"
                        "print(json.dumps([(d.metadata['Name'], d.version, d.requires or [],"
                        "d.metadata.get_all('Provides-Extra', [])) for d in m.distributions()]))"
                    ),
                ],
                timeout=30,
            )
            provider = InMemoryProvider()
            for name, version, requirements, extras in json.loads(installed):
                if canonical_name(name) == canonical_name(metadata.name):
                    raise BuildError(f"Distribution is already present: {metadata.name}")
                provider.add_package(
                    name,
                    version,
                    requirements,
                    optional_dependencies={extra: () for extra in extras},
                )
            Resolver(provider, applies=context.applies).resolve(metadata.requires_dist)
            plan = plan_wheel_install(
                target, artifact.path.name, content, editable_root=project.root
            )
            execute_wheel_install(plan, content)
    return plan
