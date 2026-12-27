"""Cache verified deterministic Evok Build artifacts by their build inputs."""

from __future__ import annotations

import hashlib
import json
import shutil
import sys
import sysconfig
import tempfile
import zlib
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path

import evok_build
from evok_build import Builder, BuildPlan

from evok.cache import default_cache_dir
from evok.declared_build import (
    BuildError,
    BuildReceipt,
    DeclaredArtifact,
    _load_backend,
    _sdist_metadata,
    build_declared,
)
from evok.filesystem import is_redirect
from evok.project import Project
from evok.project_files import project_mutex, replace_project_file
from evok.wheel_install import plan_wheel_install

# Source inventory of the independently qualified Evok Build 0.2.2 backend.
_QUALIFIED_DECLARED_BACKEND = "986e9fb14ad130ea871b60012a0f484ba6d9d0319966369db2138aeda2a905db"


def _digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _backend_fingerprint() -> tuple[tuple[str, str], ...]:
    backend = Path(evok_build.__file__).parent
    return tuple(
        (path.relative_to(backend).as_posix(), _digest(path))
        for path in sorted(backend.rglob("*.py"))
    )


def _identity(project: Project, plan: BuildPlan, backend: tuple) -> str:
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
    return hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()


def _stage(
    builder: Builder, plan: BuildPlan, key: str, cache: Path, stage: Path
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
            or _identity(current, Builder(current).plan(plan.target), _backend_fingerprint()) != key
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


def _matching_backend(path: Path, fingerprint: tuple[tuple[str, str], ...]) -> bool:
    """Identify a source-only copy of the installed Evok Build implementation."""
    inventory = json.dumps(fingerprint, separators=(",", ":")).encode()
    if hashlib.sha256(inventory).hexdigest() != _QUALIFIED_DECLARED_BACKEND:
        return False
    package = path / "evok_build"
    if is_redirect(package) or not package.is_dir() or set(path.iterdir()) != {package}:
        return False
    files = tuple(sorted(package.iterdir()))
    if any(is_redirect(file) or not file.is_file() or file.suffix != ".py" for file in files):
        return False
    return tuple((file.name, _digest(file)) for file in files) == fingerprint


def build_declared_cached(
    directory: Path | str,
    destination: Path | str,
    *,
    index_url: str,
    config_settings: dict | None = None,
) -> BuildReceipt:
    """Reuse native artifacts for a verified equivalent declared backend."""
    project, backend, paths = _load_backend(directory)
    if (
        backend == "evok_build.backend"
        and not project.build_system.requires
        and not config_settings
        and not project.config.get("tool", {}).get("evok")
        and len(paths) == 1
        and _matching_backend(paths[0], _backend_fingerprint())
    ):
        return _build_cached(project, destination, declared_path=paths[0])
    return build_declared(
        directory, destination, index_url=index_url, config_settings=config_settings,
    )


def build_native_cached(directory: Path | str, destination: Path | str) -> BuildReceipt:
    """Build or reuse native wheel and sdist bytes and report their verified identities."""
    return _build_cached(Project.load(directory), destination)


def _build_cached(
    project: Project, destination: Path | str, *, declared_path: Path | None = None,
) -> BuildReceipt:
    builder = Builder(project)
    plans = (builder.plan("wheel"), builder.plan("sdist"))
    backend = _backend_fingerprint()
    keys = tuple(_identity(project, plan, backend) for plan in plans)
    manifest = _digest(project.root / "pyproject.toml")
    cache = default_cache_dir() / "builds"
    cache.mkdir(parents=True, exist_ok=True, mode=0o700)
    if cache.is_symlink():
        raise BuildError("Native build cache must be a real directory")
    destination = Path(destination).resolve()
    with tempfile.TemporaryDirectory(prefix="evok-native-build-") as temporary:
        stage = Path(temporary)
        artifacts = tuple(
            _stage(builder, plan, key, cache / key, stage)
            for plan, key in zip(plans, keys, strict=True)
        )
        current = Project.load(project.root)
        refreshed = Builder(current)
        current_backend = _backend_fingerprint()
        if current.config != project.config or keys != tuple(
            _identity(current, refreshed.plan(target), current_backend)
            for target in ("wheel", "sdist")
        ):
            raise BuildError("Native build inputs changed while preparing artifacts")
        if declared_path is not None:
            _, _, current_paths = _load_backend(project.root)
            if current_paths != (declared_path,) or not _matching_backend(declared_path, current_backend):
                raise BuildError("Declared backend changed while preparing cached artifacts")
            files = {}
            _sdist_metadata(artifacts[1].path, source_files=files)
            artifacts = (
                replace(artifacts[0], bootstrap_requirements=()),
                replace(
                    artifacts[1], bootstrap_requirements=(),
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
        "evok_build.builder" if declared_path is None else "evok_build.backend",
        manifest,
        sys.version.split()[0],
        sys.implementation.name,
        sysconfig.get_platform(),
        (),
        published,
        (declared_path.relative_to(project.root).as_posix(),) if declared_path is not None else None,
    )
