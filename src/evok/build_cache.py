"""Cache verified deterministic Evok Build artifacts by their build inputs."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import sys
import sysconfig
import tempfile
import zipfile
import zlib
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path

import evok_build
from evok_build import Builder, BuildPlan

from evok.cache import default_cache_dir
from evok.declared_build import (
    BuildError,
    BuildReceipt,
    DeclaredArtifact,
    WorkspaceBuildRequirement,
    _build_inputs,
    _load_backend,
    _sdist_metadata,
    _WorkspaceBuildWheel,
    build_declared,
)
from evok.filesystem import is_redirect
from evok.index import LocalWheelFile, WheelCandidate, WheelFile
from evok.install import InstallInputs, _resolve_install
from evok.metadata import PyPISimpleClient
from evok.pep440 import BitPackedVersion
from evok.project import Project
from evok.project_files import project_mutex, replace_project_file
from evok.resolver import ResolutionError, canonical_name
from evok.targets import ResolutionTarget, TargetContext
from evok.wheel_install import _archive_files, plan_wheel_install
from evok.wheel_tags import WheelName
from evok.workspace import Workspace

# Source inventory of the independently qualified Evok Build 0.2.2 backend.
_QUALIFIED_DECLARED_BACKEND = "986e9fb14ad130ea871b60012a0f484ba6d9d0319966369db2138aeda2a905db"
# Published wheel for the same qualified backend.
_QUALIFIED_BACKEND_WHEEL = (
    "evok_build-0.2.2-py3-none-any.whl",
    "80487c6b32f6600e401c4cc42174f3641552d2d48a548f06bdaf81d1b1c1b3d0",
)
# The published wheel's members and executable modes. A workspace build can
# have different compressed bytes on a different platform.
_QUALIFIED_WORKSPACE_PAYLOAD = "5d35a6dec07ce44407f5038cdbd41e84c31f78c2c2f7e176de7341ecc4239b94"
# Independently qualified with Evok Build 0.2.2. This wheel adds no startup hooks
# or files that overlap the backend, and its contents are pinned by digest.
_QUALIFIED_BOOTSTRAP_WHEEL = (
    "packaging-26.4-py3-none-any.whl",
    "81383611a09c1bc0b08b76e0fd5829d7c6824c65b27a6aee339da133f4233ea2",
)
_EXACT_REQUIREMENT = re.compile(r"([A-Za-z0-9_.-]+)\s*==\s*([0-9]+(?:\.[0-9]+)+)")


def _digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _backend_fingerprint() -> tuple[tuple[str, str], ...]:
    backend = Path(evok_build.__file__).parent
    return tuple(
        (path.relative_to(backend).as_posix(), _digest(path))
        for path in sorted(backend.rglob("*.py"))
    )


def _identity(
    project: Project, plan: BuildPlan, backend: tuple,
    requirements: tuple[tuple[str, str], ...], configuration: str,
    workspace_input: str = "",
) -> str:
    readme = project.config["project"].get("readme")
    if isinstance(readme, Mapping):
        readme = readme.get("file")
    inputs = {
        "schema": 1,
        "target": plan.target,
        "filename": plan.filename,
        "python": sys.version,
        "platform": sysconfig.get_platform(),
        "compression": zlib.ZLIB_RUNTIME_VERSION,
        "backend": backend,
        "manifest": _digest(project.root / "pyproject.toml"),
        "readme": _digest(project.root / readme) if readme else None,
        "contents": [
            (
                file.path.as_posix(),
                file.archive_path,
                _digest(path),
                path.stat().st_mode & 0o111,
            )
            for file in plan.files
            for path in (project.root / file.path,)
        ],
        "generated": plan.generated,
    }
    if requirements:
        inputs["build_requirements"] = requirements
    if configuration:
        inputs["configuration"] = configuration
    if workspace_input:
        inputs["workspace_input"] = workspace_input
    return hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()


def _stage(
    builder: Builder, plan: BuildPlan, key: str, cache: Path, stage: Path,
    requirements: tuple[tuple[str, str], ...], configuration: str,
    workspace_input: str = "",
) -> DeclaredArtifact:
    index = cache / "receipt.json"
    stored = cache / plan.filename
    path = stage / plan.filename
    cache.mkdir(exist_ok=True, mode=0o700)
    if cache.is_symlink():
        raise BuildError("Native build cache entries must be real directories")
    with project_mutex(cache):
        try:
            if not index.is_symlink() and not stored.is_symlink() and stored.is_file():
                record = json.loads(index.read_bytes())
                if record["input_sha256"] == key and record["sha256"] == _digest(stored):
                    shutil.copyfile(stored, path)
                    if _digest(path) == record["sha256"]:
                        return DeclaredArtifact(
                            plan.target, path, record["sha256"], (), False, key, "hit"
                        )
        except (OSError, ValueError, KeyError, TypeError):
            pass
        artifact = builder.execute(plan, stage)
        if plan.target == "wheel":
            plan_wheel_install(stage, path.name, path.read_bytes())
        else:
            _sdist_metadata(path)
        if _digest(path) != artifact.sha256:
            raise BuildError("Native build output changed during verification")
        current = Project.load(plan.project_root)
        if (
            current.config != builder.project.config
            or _identity(
                current, Builder(current).plan(plan.target), _backend_fingerprint(),
                requirements, configuration, workspace_input,
            ) != key
        ):
            raise BuildError("Native build inputs changed before cache publication")
        with tempfile.TemporaryDirectory(prefix=".write-", dir=cache) as writing:
            copy = Path(shutil.copyfile(path, Path(writing) / path.name))
            copy.replace(stored)
        if index.is_symlink():
            index.unlink()
        replace_project_file(
            index,
            json.dumps({"input_sha256": key, "sha256": artifact.sha256}).encode(),
        )
        return DeclaredArtifact(plan.target, path, artifact.sha256, (), False, key, "miss")


def _qualified_backend(fingerprint: tuple[tuple[str, str], ...]) -> bool:
    inventory = json.dumps(fingerprint, separators=(",", ":")).encode()
    return hashlib.sha256(inventory).hexdigest() == _QUALIFIED_DECLARED_BACKEND


def _matching_backend(path: Path, fingerprint: tuple[tuple[str, str], ...]) -> bool:
    """Identify a source-only copy of the installed Evok Build implementation."""
    package = path / "evok_build"
    if is_redirect(package) or not package.is_dir() or set(path.iterdir()) != {package}:
        return False
    files = tuple(sorted(package.iterdir()))
    if any(is_redirect(file) or not file.is_file() or file.suffix != ".py" for file in files):
        return False
    return tuple((file.name, _digest(file)) for file in files) == fingerprint


def _workspace_backend_plan(member: Project) -> tuple[Builder, BuildPlan, str] | None:
    project, backend, paths = _load_backend(member.root)
    fingerprint = _backend_fingerprint()
    if (
        project != member or project.version != "0.2.2" or backend != "evok_build.backend"
        or project.build_system.requires or len(paths) != 1 or not _qualified_backend(fingerprint)
        or not _matching_backend(paths[0], fingerprint)
    ):
        return None
    builder = Builder(project)
    plan = builder.plan("wheel")
    return builder, plan, _identity(project, plan, fingerprint, (), "")


@dataclass(frozen=True)
class _WorkspaceBootstrap:
    wheel: _WorkspaceBuildWheel
    input_sha256: str

    def verify(self, workspace: Workspace | None) -> None:
        source = self.wheel.source
        member = workspace.projects.get(source.name) if workspace else None
        if member is not None and member.root == workspace.root / source.path:
            planned = _workspace_backend_plan(member)
            if planned is not None and planned[2] == self.input_sha256:
                return
        raise BuildError("Workspace bootstrap inputs changed while preparing cached artifacts")


@dataclass(frozen=True)
class _VerifiedBootstrap:
    inputs: InstallInputs
    wheels: tuple[WheelFile, ...]
    index_url: str
    workspace: _WorkspaceBootstrap | None

    @property
    def identities(self) -> tuple[tuple[str, str], ...]:
        return tuple(sorted((wheel.filename, wheel.sha256) for wheel in self.wheels))

    def verify_sources(self, project: Project) -> None:
        workspace = Workspace.discover(project.root)
        current = _build_inputs(project, project.build_system.requires, workspace)
        if current != self.inputs or tuple(current.indexes) != tuple(self.inputs.indexes):
            raise BuildError("Declared backend changed while preparing cached artifacts")
        root = current.source_root or project.root
        for wheel in self.wheels:
            if isinstance(wheel, LocalWheelFile):
                parsed = WheelName.parse(wheel.filename)
                assert parsed is not None
                selected = LocalWheelFile.select(wheel.source, root, canonical_name(parsed.distribution))
                if selected.path != wheel.path:
                    raise BuildError("Local bootstrap wheel path changed while preparing cached artifacts")
                wheel.download(PyPISimpleClient(self.index_url))
        if self.workspace is not None:
            self.workspace.verify(workspace)


def _build_cache_root() -> Path:
    cache = default_cache_dir() / "builds"
    cache.mkdir(parents=True, exist_ok=True, mode=0o700)
    if cache.is_symlink():
        raise BuildError("Native build cache must be a real directory")
    return cache


def _workspace_wheel_payload(path: Path) -> str:
    with zipfile.ZipFile(path) as wheel:
        records = [
            (name, info.external_attr >> 16 & 0o111, hashlib.sha256(wheel.read(info)).hexdigest())
            for name, info in sorted(_archive_files(wheel).items())
        ]
    return hashlib.sha256(json.dumps(records, separators=(",", ":")).encode()).hexdigest()


def _workspace_bootstrap(
    workspace: Workspace, context: TargetContext, stage: Path,
) -> _WorkspaceBootstrap | None:
    member = workspace.projects["evok-build"]
    planned = _workspace_backend_plan(member)
    if planned is None or (
        member.metadata.requires_python and not context.allows_python(member.metadata.requires_python)
    ):
        return None
    builder, plan, key = planned
    manifest = _digest(member.root / "pyproject.toml")
    artifact = _stage(builder, plan, key, _build_cache_root() / key, stage, (), "")
    if plan.filename != _QUALIFIED_BACKEND_WHEEL[0]:
        return None
    try:
        if _workspace_wheel_payload(artifact.path) != _QUALIFIED_WORKSPACE_PAYLOAD:
            return None
    except (OSError, ValueError, zipfile.BadZipFile):
        return None
    source = WorkspaceBuildRequirement(
        "evok-build", member.root.relative_to(workspace.root).as_posix(), manifest,
        plan.filename, artifact.sha256, (), (),
    )
    return _WorkspaceBootstrap(
        _WorkspaceBuildWheel(
            plan.filename, artifact.path.as_uri(), artifact.sha256, artifact_path=artifact.path, source=source,
        ),
        key,
    )


def _verified_bootstrap(
    project: Project, requires: tuple[str, ...], index_url: str, stage: Path, *, vendored: bool,
) -> _VerifiedBootstrap | None:
    pins = set()
    for declaration in requires:
        match = _EXACT_REQUIREMENT.fullmatch(declaration.strip())
        if match is None:
            return None
        pins.add((canonical_name(match[1]), match[2]))
    expected = set()
    if ("packaging", "26.4") in pins:
        pins.remove(("packaging", "26.4"))
        expected.add(_QUALIFIED_BOOTSTRAP_WHEEL)
    if not vendored:
        if ("evok-build", "0.2.2") not in pins:
            return None
        pins.remove(("evok-build", "0.2.2"))
        expected.add(_QUALIFIED_BACKEND_WHEEL)
    if pins or len(expected) != len(requires):
        return None

    workspace = Workspace.discover(project.root)
    inputs = _build_inputs(project, requires, workspace)
    if inputs.directory_sources:
        return None
    context = TargetContext(ResolutionTarget.current())
    workspace_bootstrap = None
    if workspace is not None and not vendored and "evok-build" in inputs.workspace_build_sources:
        workspace_bootstrap = _workspace_bootstrap(workspace, context, stage)
        if workspace_bootstrap is None:
            return None
        expected.remove(_QUALIFIED_BACKEND_WHEEL)
        expected.add((workspace_bootstrap.wheel.filename, workspace_bootstrap.wheel.sha256))

    # Only the verified workspace wheel can participate in the cache probe.
    local_names = frozenset({"evok-build"}) if workspace_bootstrap else frozenset()
    selection = replace(
        inputs, workspace_build_sources=local_names,
        unclaimed_members=inputs.unclaimed_members | (inputs.workspace_build_sources - local_names),
    )
    client = PyPISimpleClient(index_url)
    candidate = (
        WheelCandidate(
            "evok-build", BitPackedVersion("0.2.2"), wheel=workspace_bootstrap.wheel,
            _client=client, _context=context, use_archive=True,
        )
        if workspace_bootstrap is not None else None
    )
    try:
        plan = _resolve_install(
            selection, index_url, context, wheels_only=True,
            build_candidate=(lambda name: candidate) if candidate is not None else None,
        )
    except ResolutionError:
        return None
    bootstrap = _VerifiedBootstrap(inputs, plan.wheels, plan.index_url, workspace_bootstrap)
    if (
        set(bootstrap.identities) != expected or len(plan.wheels) != len(expected)
        or any(type(wheel) not in (WheelFile, LocalWheelFile, _WorkspaceBuildWheel) for wheel in plan.wheels)
    ):
        return None
    for wheel in plan.wheels:
        wheel.download(PyPISimpleClient(wheel.index_url) if wheel.index_url else client)
    return bootstrap


def build_declared_cached(
    directory: Path | str,
    destination: Path | str,
    *,
    index_url: str,
    config_settings: dict | None = None,
) -> BuildReceipt:
    """Reuse native artifacts for a verified equivalent declared backend."""
    project, backend, paths = _load_backend(directory)
    requires = project.build_system.requires
    settings = project.config.get("tool", {}).get("evok", {})
    if (
        backend == "evok_build.backend" and isinstance(settings, Mapping)
        and settings.keys() <= {"sources", "indexes", "workspace"}
    ):
        fingerprint = _backend_fingerprint()
        if _qualified_backend(fingerprint):
            vendored = len(paths) == 1 and _matching_backend(paths[0], fingerprint)
            if vendored or (not paths and requires):
                with tempfile.TemporaryDirectory(prefix="evok-bootstrap-") as temporary:
                    bootstrap = _verified_bootstrap(
                        project, requires, index_url, Path(temporary), vendored=vendored,
                    )
                    if bootstrap is not None:
                        return _build_cached(
                            project, destination, backend_paths=paths, bootstrap=bootstrap,
                            config_settings=config_settings,
                        )
    if backend in {"flit_core.buildapi", "hatchling.build", "uv_build"} and not paths:
        from evok.isolated_cache import build_isolated_cached

        receipt = build_isolated_cached(project, destination, index_url, config_settings)
        if receipt is not None:
            return receipt
    return build_declared(
        directory, destination, index_url=index_url, config_settings=config_settings,
    )


def build_native_cached(directory: Path | str, destination: Path | str) -> BuildReceipt:
    """Build or reuse native wheel and sdist bytes and report their verified identities."""
    return _build_cached(Project.load(directory), destination)


def _build_cached(
    project: Project, destination: Path | str, *, backend_paths: tuple[Path, ...] | None = None,
    bootstrap: _VerifiedBootstrap | None = None,
    config_settings: dict | None = None,
) -> BuildReceipt:
    builder = Builder(project)
    plans = (builder.plan("wheel"), builder.plan("sdist"))
    backend = _backend_fingerprint()
    if backend_paths is not None and not _qualified_backend(backend):
        raise BuildError("Declared backend changed while preparing cached artifacts")
    # The qualified hooks ignore these settings. Preserve the invocation identity
    # without exposing setting values in a receipt or cache record.
    config_keys = tuple(sorted(config_settings or {}))
    configuration = json.dumps(config_settings, sort_keys=True) if config_settings else ""
    requirements = bootstrap.identities if bootstrap else ()
    workspace = bootstrap.workspace if bootstrap else None
    workspace_input = json.dumps((workspace.wheel.source.path, workspace.input_sha256)) if workspace else ""
    keys = tuple(
        _identity(project, plan, backend, requirements, configuration, workspace_input) for plan in plans
    )
    manifest = _digest(project.root / "pyproject.toml")
    cache = _build_cache_root()
    destination = Path(destination).resolve()
    with tempfile.TemporaryDirectory(prefix="evok-native-build-") as temporary:
        stage = Path(temporary)
        artifacts = tuple(
            _stage(builder, plan, key, cache / key, stage, requirements, configuration, workspace_input)
            for plan, key in zip(plans, keys, strict=True)
        )
        current = Project.load(project.root)
        refreshed = Builder(current)
        current_backend = _backend_fingerprint()
        if current.config != project.config or keys != tuple(
            _identity(current, refreshed.plan(target), current_backend, requirements, configuration, workspace_input)
            for target in ("wheel", "sdist")
        ):
            raise BuildError("Native build inputs changed while preparing artifacts")
        if backend_paths is not None:
            _, _, current_paths = _load_backend(project.root)
            if (
                current_paths != backend_paths
                or any(not _matching_backend(path, current_backend) for path in backend_paths)
            ):
                raise BuildError("Declared backend changed while preparing cached artifacts")
            if bootstrap is not None:
                bootstrap.verify_sources(current)
            files = {}
            _sdist_metadata(artifacts[1].path, source_files=files)
            provenance = (workspace.wheel.source,) if workspace else ()
            artifacts = (
                replace(
                    artifacts[0], requirements=requirements, bootstrap_requirements=requirements,
                    workspace_requirements=provenance,
                ),
                replace(
                    artifacts[1], requirements=requirements, bootstrap_requirements=requirements,
                    workspace_requirements=provenance,
                    source_files=tuple(sorted(files.items())),
                ),
            )
        destination.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".evok-build-", dir=destination) as landing:
            copies = [
                Path(shutil.copyfile(artifact.path, Path(landing) / artifact.path.name))
                for artifact in artifacts
            ]
            for path in copies:
                existing = destination / path.name
                if existing.is_symlink() or existing.is_dir():
                    raise BuildError(f"Cannot replace existing build destination {existing.name}")
            published = tuple(
                replace(artifact, path=copy.replace(destination / copy.name))
                for artifact, copy in zip(artifacts, copies, strict=True)
            )
    return BuildReceipt(
        "evok_build.builder" if backend_paths is None else "evok_build.backend",
        manifest,
        sys.version.split()[0],
        sys.implementation.name,
        sysconfig.get_platform(),
        config_keys,
        published,
        tuple(path.relative_to(project.root).as_posix() for path in backend_paths)
        if backend_paths is not None else None,
    )
