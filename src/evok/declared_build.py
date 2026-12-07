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
import zipfile
from dataclasses import asdict, dataclass, replace
from pathlib import Path, PurePosixPath

from evok.index import WheelFile, _wheel_metadata
from evok.install import InstallInputs, _resolve_install, execute_install
from evok.metadata import parse_metadata_bytes
from evok.pep440 import BitPackedVersion
from evok.project import Project
from evok.resolver import canonical_name
from evok.targets import ResolutionTarget, TargetContext
from evok.wheel_install import plan_wheel_install
from evok.workspace import Workspace, declared_sources


class BuildError(ValueError):
    """The declared backend or its output failed qualification."""


@dataclass(frozen=True)
class DeclaredArtifact:
    target: str
    path: Path
    sha256: str
    requirements: tuple[tuple[str, str], ...]
    metadata_prepared: bool


@dataclass(frozen=True)
class BuildReceipt:
    backend: str
    pyproject_sha256: str
    python: str
    implementation: str
    platform: str
    config_keys: tuple[str, ...]
    artifacts: tuple[DeclaredArtifact, ...]

    def to_json(self) -> str:
        """Serialize a success receipt with portable artifact identities."""
        data = asdict(self)
        for item in data["artifacts"]:
            item["filename"] = item.pop("path").name
        return (
            json.dumps(
                {"schema": 1, "cache": "disabled", "outcome": "verified", **data},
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
    scripts = environment / "bin"
    variables = {key: value for key, value in os.environ.items() if not key.startswith("PYTHON")}
    inherited = variables.get("VIRTUAL_ENV")
    excluded = {Path(sys.prefix) / "bin"} if sys.prefix != sys.base_prefix else set()
    if inherited:
        excluded.add(Path(inherited) / "bin")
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
        str(scripts / "python"),
        "-I",
        str(Path(__file__).with_name("_build_worker.py").resolve()),
        str(request),
        str(result),
    ]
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


def _environment(
    project: Project,
    state: Path,
    index_url: str,
    requirements: tuple[str, ...],
    previous: tuple[WheelFile, ...] | None = None,
):
    manifest = state / "pyproject.toml"
    manifest.write_text('[project]\nname = "build-environment"\n', encoding="utf-8")
    workspace = Workspace.discover(project.root)
    sources = workspace.sources if workspace else declared_sources(project, {})
    index_only = frozenset(name for name, kind in sources.items() if kind == "index")
    inputs = InstallInputs(
        Project.load(state),
        requirements,
        index_only=index_only,
        unclaimed_members=(
            frozenset(workspace.projects) - workspace.sources.keys() - workspace.local_names
            if workspace
            else frozenset()
        ),
        unavailable_workspace=workspace.local_names if workspace else frozenset(),
    )
    context = TargetContext(ResolutionTarget.current())
    plan = _resolve_install(
        inputs, index_url, context, previous, allow_new_wheels=previous is not None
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
    path = directory / name
    if path.is_symlink() or not (path.is_dir() if is_directory else path.is_file()):
        raise BuildError(f"Backend did not produce {name}")
    return path


def _sdist_metadata(path: Path) -> bytes:
    root = path.name.removesuffix(".tar.gz")
    with tarfile.open(path, "r:gz") as archive:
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
            ):
                raise BuildError(f"Unsupported source distribution member: {member.name!r}")
            paths.add(name)
        metadata = archive.getmember(f"{root}/PKG-INFO")
        project = archive.getmember(f"{root}/pyproject.toml")
        if not metadata.isfile() or not project.isfile() or metadata.size > 4 * 1024 * 1024:
            raise BuildError("Invalid metadata in source distribution")
        with archive.extractfile(metadata) as stream:
            return stream.read()


def _build(
    project: Project,
    state: Path,
    index_url: str,
    backend_path: tuple[Path, ...],
    target: str,
    config_settings: dict | None,
):
    state.mkdir()
    bootstrap = project.build_system.requires
    environment, wheels = _environment(project, state, index_url, bootstrap)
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
            environment, wheels = _environment(
                project, state, index_url, (*bootstrap, *additions), wheels
            )

    output = state / "artifacts"
    output.mkdir()
    arguments = {"config_settings": config_settings}
    prepared = None
    if target == "wheel":
        metadata_dir = state / "metadata"
        metadata_dir.mkdir()
        has_metadata, name = _hook(
            project,
            environment,
            state,
            backend_path,
            "prepare_metadata_for_build_wheel",
            optional=True,
            metadata_directory=str(metadata_dir),
            **arguments,
        )
        if has_metadata:
            metadata = _output(metadata_dir, name, ".dist-info", is_directory=True)
            prepared = _output(metadata, "METADATA", "METADATA").read_bytes()
            arguments["metadata_directory"] = str(metadata)
    arguments[f"{target}_directory"] = str(output)
    _, name = _hook(project, environment, state, backend_path, f"build_{target}", **arguments)
    path = _output(output, name, ".whl" if target == "wheel" else ".tar.gz")
    try:
        if target == "wheel":
            content = path.read_bytes()
            plan_wheel_install(environment, path.name, content)
            raw_metadata = _wheel_metadata(content)
            if prepared is not None and raw_metadata != prepared:
                raise BuildError("Wheel METADATA differs from prepared metadata")
        else:
            raw_metadata = _sdist_metadata(path)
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
    )
    return artifact, identity


def build_declared(
    directory: Path | str,
    dist: Path | str,
    *,
    index_url: str = "https://pypi.org/simple/",
    config_settings: dict | None = None,
) -> BuildReceipt:
    """Build and verify a declared wheel and sdist in separate build environments."""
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
    configuration = hashlib.sha256((project.root / "pyproject.toml").read_bytes()).hexdigest()
    destination = Path(dist).resolve()
    with tempfile.TemporaryDirectory(prefix="evok-declared-") as temporary:
        state = Path(temporary).resolve()
        artifacts, identities = zip(
            *(
                _build(
                    project, state / target, index_url, tuple(backend_path), target, config_settings
                )
                for target in ("wheel", "sdist")
            ),
            strict=True,
        )
        if identities[0] != identities[1]:
            raise BuildError("Wheel and source distribution declare different identities")
        destination.mkdir(parents=True, exist_ok=True)
        for artifact in artifacts:
            existing = destination / artifact.path.name
            if existing.is_symlink() or existing.is_dir():
                raise BuildError(f"Cannot replace existing build destination {existing.name}")
        with tempfile.TemporaryDirectory(prefix=".evok-build-", dir=destination) as landing:
            copies = [Path(shutil.copy2(artifact.path, landing)) for artifact in artifacts]
            published = tuple(
                replace(artifact, path=copy.replace(destination / copy.name))
                for artifact, copy in zip(artifacts, copies, strict=True)
            )
    return BuildReceipt(
        backend,
        configuration,
        sys.version.split()[0],
        sys.implementation.name,
        sysconfig.get_platform(),
        tuple(sorted(config_settings or {})),
        published,
    )
