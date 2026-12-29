"""Cache artifacts from qualified isolated PEP 517 backends."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import sys
import sysconfig
import tarfile
import tempfile
import zlib
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path

from evok.build_cache import _build_cache_root, _digest
from evok.cache import default_cache_dir
from evok.declared_build import (
    BuildError,
    BuildReceipt,
    DeclaredArtifact,
    _build,
    _publish_artifacts,
    _sdist_metadata,
    _WorkspaceBuilds,
)
from evok.filesystem import is_redirect, open_regular, walk_paths
from evok.index import WheelFile
from evok.install import InstallInputs, _resolve_install
from evok.metadata import PyPISimpleClient
from evok.project import Project
from evok.project_files import project_mutex, replace_project_file
from evok.resolver import ResolutionError, canonical_name
from evok.targets import ResolutionTarget, TargetContext
from evok.workspace import Workspace

_TARGETS = {"wheel": ".whl", "sdist": ".tar.gz"}
_EXCLUDED_ROOT = frozenset({".git", ".evok", ".venv", "dist"})
# ZIP timestamps cannot represent years beyond 2107.
_MAX_ARCHIVE_EPOCH = 4_354_819_199
_FLIT_WHEEL = (
    "flit_core-3.12.0-py3-none-any.whl",
    "e7a0304069ea895172e3c7bb703292e992c5d1555dd1233ab7b5621b5b69e62c",
)
_UV_BUILD_WHEELS = frozenset({
    (
        "uv_build-0.13.9-py3-none-macosx_11_0_arm64.whl",
        "cb4356558f1e44e52897695b9a9e3506b73ad5f59cbe93a4ff1dd9a740fae04c",
    ),
    (
        "uv_build-0.13.9-py3-none-manylinux_2_17_x86_64.manylinux2014_x86_64.whl",
        "56fce70783044968debb3277cb75e7bcdf0e5fc899bbfa5660f15ae338c11830",
    ),
    (
        "uv_build-0.13.9-py3-none-win_amd64.whl",
        "54210df08180d2e55222ff390cf53ac5ed5902f166decff210cc32955d0317fd",
    ),
})
_UV_FRONTEND_ENV = {"UV_CACHE_DIR", "UV_NO_CACHE", "UV_NO_CONFIG", "UV_PYTHON_DOWNLOADS"}
_HATCHLING_REQUIREMENTS = (
    "hatchling==1.27.0", "packaging==26.4", "pathspec==0.12.1", "pluggy==1.7.0",
    "trove-classifiers==2025.5.9.12",
)
_HATCHLING_WHEELS = frozenset({
    ("hatchling-1.27.0-py3-none-any.whl", "d3a2f3567c4f926ea39849cdf924c7e99e6686c9c8e288ae1037c8fa2a5d937b"),
    ("packaging-26.4-py3-none-any.whl", "81383611a09c1bc0b08b76e0fd5829d7c6824c65b27a6aee339da133f4233ea2"),
    ("pathspec-0.12.1-py3-none-any.whl", "a0d503e138a4c123b27490a4f7beda6a01c6f288df0e4a8b79c7eb0dc7b4cc08"),
    ("pluggy-1.7.0-py3-none-any.whl", "7dd7b0d8832ba3cb632c306926ded123429211b83641b35dc5c41ad2d34f9bec"),
    ("trove_classifiers-2025.5.9.12-py3-none-any.whl", "e381c05537adac78881c8fa345fd0e9970159f4e4a04fcc42cfd3129cca640ce"),
})
_HATCHLING_SELECTION_FILES = {".git", ".hg", ".gitignore", ".hgignore", "hatch.toml"}


def _key(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _walk_error(error: OSError) -> None:
    raise error


def _custom_environment(backend: str) -> bool:
    if any(name.startswith(("LD_", "DYLD_")) for name in os.environ):
        return True
    if backend == "flit_core.buildapi":
        return any(name.startswith("FLIT_") for name in os.environ)
    if backend == "hatchling.build":
        return any(name.startswith("HATCH_") for name in os.environ)
    return any(name.startswith("UV_") and name not in _UV_FRONTEND_ENV for name in os.environ)


def _qualified_wheels(project: Project, backend: str) -> frozenset[tuple[str, str]]:
    tool = project.config.get("tool", {})
    if "evok" in tool:
        return frozenset()
    requires = project.build_system.requires
    if (
        backend == "flit_core.buildapi" and "flit" not in tool
        and requires in (("flit-core==3.12.0",), ("flit_core==3.12.0",))
    ):
        return frozenset({_FLIT_WHEEL})
    if (
        backend == "uv_build" and "uv" not in tool
        and requires in (("uv-build==0.13.9",), ("uv_build==0.13.9",))
        and not any(
            (directory / "uv.toml").exists() for directory in (project.root, *project.root.parents)
        )
    ):
        return _UV_BUILD_WHEELS
    if (
        backend == "hatchling.build" and "hatch" not in tool
        and tuple(sorted(requires)) == _HATCHLING_REQUIREMENTS
        and not any(
            (directory / name).exists()
            for directory in (project.root, *project.root.parents)
            for name in _HATCHLING_SELECTION_FILES
        )
        and not any((project.root / name).exists() for name in _EXCLUDED_ROOT)
    ):
        return _HATCHLING_WHEELS
    return frozenset()


def _inventory(root: Path) -> str | None:
    records = []
    for directory, directories, files in walk_paths(root, on_error=_walk_error):
        ignored = _EXCLUDED_ROOT if directory == root else frozenset()
        directories[:] = sorted(set(directories) - ignored)
        if is_redirect(directory):
            return None
        records.append((directory.relative_to(root).as_posix(), stat.S_IMODE(directory.stat().st_mode)))
        for name in sorted(set(files) - ignored):
            path = directory / name
            if is_redirect(path):
                return None
            with os.fdopen(open_regular(path), "rb") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    return None
                records.append((
                    path.relative_to(root).as_posix(), stat.S_IMODE(info.st_mode),
                    hashlib.file_digest(stream, "sha256").hexdigest(),
                ))
    return _key(records)


def _static_metadata(project: Project) -> bool:
    metadata = project.config.get("project", {})
    if not project.name or not project.version or "description" not in metadata or project.metadata.dynamic:
        return False
    module = re.sub(r"[-_.]+", "_", project.name)
    if not ((project.root / "src" / module / "__init__.py").is_file() or (project.root / "src" / f"{module}.py").is_file()):
        return False
    paths = list(metadata.get("license-files", ()))
    for field in ("readme", "license"):
        declaration = metadata.get(field)
        if isinstance(declaration, Mapping):
            declaration = declaration.get("file")
        elif field == "license":
            declaration = None
        if declaration is not None:
            paths.append(declaration)
    return all(
        isinstance(path, str) and re.fullmatch(r"[A-Za-z0-9_.-]+", path)
        and path not in _EXCLUDED_ROOT | {".", ".."} and (project.root / path).is_file()
        for path in paths
    )


def _input_key(project: Project, source: str, epoch: str, wheels: tuple[WheelFile, ...], settings: dict | None) -> str:
    return _key({
        "schema": "isolated-build-1", "source": source, "backend": project.build_system.backend,
        "wheels": [(wheel.filename, wheel.sha256) for wheel in wheels],
        "python": [sys.version, sys.implementation.name, sysconfig.get_platform(), zlib.ZLIB_RUNTIME_VERSION],
        "source_date_epoch": epoch, "config_settings": settings or {},
    })


def _read_artifacts(
    cache: Path, key: str, stage: Path, requirements: tuple[tuple[str, str], ...],
) -> tuple[DeclaredArtifact, ...] | None:
    receipt = cache / "receipt.json"
    if is_redirect(receipt) or not receipt.is_file():
        return None
    try:
        record = json.loads(receipt.read_bytes())
        if record["input_sha256"] != key:
            return None
        artifacts = []
        for target, suffix in _TARGETS.items():
            item = record["artifacts"][target]
            filename, digest, prepared = item
            if (
                Path(filename).name != filename or "\\" in filename or not filename.endswith(suffix)
                or not isinstance(prepared, bool)
            ):
                return None
            cached = cache / filename
            if is_redirect(cached) or not cached.is_file():
                return None
            path = Path(shutil.copyfile(cached, stage / filename))
            if _digest(path) != digest:
                return None
            files = None
            if target == "sdist":
                inventory = {}
                _sdist_metadata(path, source_files=inventory)
                files = tuple(sorted(inventory.items()))
            artifacts.append(DeclaredArtifact(
                target, path, digest, requirements, prepared, _key((key, target)), "hit",
                bootstrap_requirements=requirements, source_files=files,
            ))
        return tuple(artifacts)
    except (OSError, KeyError, ValueError, TypeError, tarfile.TarError):
        return None


def _store_artifacts(cache: Path, key: str, artifacts: tuple[DeclaredArtifact, ...]) -> None:
    with tempfile.TemporaryDirectory(prefix=".write-", dir=cache) as temporary:
        for artifact in artifacts:
            path = Path(shutil.copyfile(artifact.path, Path(temporary) / artifact.path.name))
            path.replace(cache / path.name)
    receipt = cache / "receipt.json"
    if is_redirect(receipt):
        receipt.unlink()
    replace_project_file(receipt, json.dumps({
        "input_sha256": key,
        "artifacts": {
            artifact.target: (artifact.path.name, artifact.sha256, artifact.metadata_prepared)
            for artifact in artifacts
        },
    }).encode())


def _run_isolated(
    project: Project, state: Path, snapshot: str, index_url: str, wheels: tuple[WheelFile, ...],
    settings: dict | None, key: str,
) -> tuple[DeclaredArtifact, ...]:
    source = state / "src"
    shutil.copytree(
        project.root, source, symlinks=True,
        ignore=lambda directory, names: _EXCLUDED_ROOT if Path(directory) == project.root else (),
    )
    staged = Project.load(source)
    if (
        staged.config != project.config or _inventory(source) != snapshot
        or _qualified_wheels(staged, project.build_system.backend)
        != _qualified_wheels(project, project.build_system.backend)
    ):
        raise BuildError("Isolated build inputs changed while staging source")
    workspace = _WorkspaceBuilds(staged, state / "workspace", index_url)
    chain = (canonical_name(project.name),)
    artifacts, identities = zip(*(
        _build(
            staged, state / target, index_url, (), target, settings, workspace, chain,
            verified_wheels=wheels,
        )[:2]
        for target in _TARGETS
    ), strict=True)
    if identities[0] != identities[1]:
        raise BuildError("Wheel and source distribution declare different identities")
    if _inventory(source) != snapshot:
        raise BuildError("Qualified backend changed its staged source")
    return tuple(
        replace(artifact, input_sha256=_key((key, artifact.target)), cache="miss")
        for artifact in artifacts
    )


def build_isolated_cached(
    project: Project, destination: Path | str, index_url: str, config_settings: dict | None,
) -> BuildReceipt | None:
    """Reuse outputs from a pinned backend for a static standalone project."""
    epoch = os.environ.get("SOURCE_DATE_EPOCH", "")
    destination = Path(destination).resolve()
    backend = project.build_system.backend
    qualified = _qualified_wheels(project, backend)
    cache_directory = default_cache_dir().resolve()
    if (
        not qualified
        or not re.fullmatch(r"[0-9]{1,10}", epoch) or int(epoch) > _MAX_ARCHIVE_EPOCH
        or _custom_environment(backend)
        or not _static_metadata(project) or Workspace.discover(project.root) is not None
        or (destination.is_relative_to(project.root) and destination != project.root / "dist")
        or (backend == "hatchling.build" and destination.is_relative_to(project.root))
        or (cache_directory.is_relative_to(project.root) and not any(
            cache_directory.is_relative_to(project.root / name) for name in _EXCLUDED_ROOT
        ))
    ):
        return None
    try:
        snapshot = _inventory(project.root)
    except OSError:
        return None
    if snapshot is None:
        return None
    if Project.load(project.root) != project:
        raise BuildError("Isolated build inputs changed before cache lookup")
    inputs = InstallInputs(project, project.build_system.requires)
    context = TargetContext(ResolutionTarget.current())
    try:
        plan = _resolve_install(inputs, index_url, context, wheels_only=True)
    except ResolutionError:
        return None
    requirements = tuple((wheel.filename, wheel.sha256) for wheel in plan.wheels)
    expected_count = len(qualified) if backend == "hatchling.build" else 1
    if len(requirements) != expected_count or not set(requirements) <= qualified:
        return None
    client = PyPISimpleClient(plan.index_url)
    for wheel in plan.wheels:
        wheel.download(client)
    key = _input_key(project, snapshot, epoch, plan.wheels, config_settings)
    manifest = _digest(project.root / "pyproject.toml")
    cache = _build_cache_root() / key
    cache.mkdir(exist_ok=True, mode=0o700)
    if is_redirect(cache):
        raise BuildError("Isolated build cache entries must be real directories")
    with tempfile.TemporaryDirectory(prefix="evok-cached-") as temporary, project_mutex(cache):
        state = Path(temporary).resolve()
        artifacts = _read_artifacts(cache, key, state, requirements)
        if artifacts is None:
            artifacts = _run_isolated(project, state, snapshot, plan.index_url, plan.wheels, config_settings, key)
        if (
            _inventory(project.root) != snapshot or os.environ.get("SOURCE_DATE_EPOCH") != epoch
            or _custom_environment(backend) or _qualified_wheels(project, backend) != qualified
            or Workspace.discover(project.root) is not None
            or _input_key(project, snapshot, epoch, plan.wheels, config_settings) != key
        ):
            raise BuildError("Isolated build inputs changed before publishing cached artifacts")
        if artifacts[0].cache == "miss":
            _store_artifacts(cache, key, artifacts)
        published = _publish_artifacts(artifacts, destination)
    return BuildReceipt(
        backend, manifest, sys.version.split()[0], sys.implementation.name,
        sysconfig.get_platform(), tuple(sorted(config_settings or {})), published, (),
    )
