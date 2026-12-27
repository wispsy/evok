"""Stage a verified source distribution and build it through isolated hooks."""

import hashlib
import io
import json
import os
import shutil
import stat
import tarfile
import tempfile
import zipfile
import zlib
from contextvars import ContextVar
from dataclasses import replace
from functools import partial
from pathlib import Path, PurePosixPath

from evok.artifact_cache import ArtifactCache
from evok.declared_build import BuildError, _build, _load_backend, _WorkspaceBuilds
from evok.filesystem import open_regular, validate_windows_component, walk_paths
from evok.git_source import GitBuildSource, GitReference, archive_commit
from evok.index import (
    DirectoryBuildSource,
    LocalDirectorySource,
    SdistFile,
    SourceWheelFile,
    _verified_read,
    _wheel_metadata,
)
from evok.metadata import PyPISimpleClient, parse_metadata_bytes
from evok.pep440 import BitPackedVersion
from evok.resolver import canonical_name

_ARCHIVE_LIMIT = 64 * 1024**2
_EXPANDED_LIMIT = 512 * 1024**2
_ENTRY_LIMIT = 20_000
_ACTIVE_SOURCES: ContextVar[tuple[str, ...]] = ContextVar("active_source_builds", default=())
_IGNORED_TREE = {".git", ".evok", ".venv", "__pycache__", "build", "dist"}


def directory_fingerprint(root: Path, copy: Path | None = None) -> str:
    """Record the source files and executable modes consumed by a directory build."""
    def walk_error(error: OSError) -> None:
        raise error

    records = []
    for directory, subdirectories, files in walk_paths(root, on_error=walk_error):
        subdirectories[:] = sorted(name for name in subdirectories if (
            name not in _IGNORED_TREE and not name.endswith(".egg-info")
        ))
        relative = directory.relative_to(root)
        records.append((relative.as_posix(), "directory"))
        if copy is not None:
            (copy / relative).mkdir(parents=True, exist_ok=True)
        for name in sorted(files):
            if name in _IGNORED_TREE or name.endswith((".pyc", ".pyo")):
                continue
            path = directory / name
            try:
                descriptor = open_regular(path)
            except OSError as error:
                raise BuildError(f"Cannot read local project source: {relative / name}") from error
            with os.fdopen(descriptor, "rb") as stream:
                mode = os.fstat(stream.fileno()).st_mode
                if not stat.S_ISREG(mode):
                    raise BuildError(f"Local project source contains a non-regular file: {relative / name}")
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
                if copy is not None:
                    stream.seek(0)
                    target = copy / relative / name
                    with target.open("xb") as output:
                        shutil.copyfileobj(stream, output)
                    target.chmod(0o644 | (mode & 0o111))
            mode &= 0o111
            records.append(((relative / name).as_posix(), mode, digest))
    return hashlib.sha256(json.dumps(records).encode()).hexdigest()


def verify_directory(
    wheel: SourceWheelFile, source: LocalDirectorySource, root: Path, name: str,
) -> SourceWheelFile:
    directory = source.locate(root, name)
    if not isinstance(wheel.source, DirectoryBuildSource) or (
        wheel.source.path != source.path or directory_fingerprint(directory) != wheel.source.sha256
    ):
        raise ValueError(f"Local directory source changed for {name}; run ev lock")
    return replace(wheel, url=directory.as_uri())


def _cached_wheel(
    artifact, source: SdistFile | DirectoryBuildSource | GitBuildSource, url: str, direct: bool, client,
):
    data = artifact.path.read_bytes()
    digest = hashlib.sha256(_wheel_metadata(data)).hexdigest()
    wheel = SourceWheelFile(
        artifact.path.name, url, artifact.sha256, digest, direct,
        source=source, build_requirements=artifact.requirements,
    )
    ArtifactCache().fetch(wheel.sha256, limit=_ARCHIVE_LIMIT, label=wheel.filename, download=lambda: data)
    wheel.download(client)
    return wheel


def prepare_directory(
    directory: Path, location: str, name: str, client: PyPISimpleClient,
) -> SourceWheelFile:
    chain = _ACTIVE_SOURCES.get()
    if name in chain:
        raise BuildError(f"Local source build dependency cycle: {' -> '.join((*chain, name))}")
    token = _ACTIVE_SOURCES.set((*chain, name))
    try:
        with tempfile.TemporaryDirectory(prefix="evok-local-source-") as temporary:
            state = Path(temporary).resolve()
            source_tree = state / "source"
            digest = directory_fingerprint(directory, source_tree)
            if directory_fingerprint(source_tree) != digest:
                raise BuildError(f"Local project source changed while reading {name}")
            project, _, backend_path = _load_backend(source_tree)
            artifact, identity, _, _ = _build(
                project, state / "build", client.index_url, backend_path, "wheel", None,
                _WorkspaceBuilds(project, state / "workspace", client.index_url), (name,),
            )
            if identity[0] != name:
                raise BuildError(f"Local source metadata does not identify {name}")
            return _cached_wheel(
                artifact, DirectoryBuildSource(location, digest), directory.as_uri(), True, client
            )
    finally:
        _ACTIVE_SOURCES.reset(token)


def _archive_members(archive):
    if isinstance(archive, zipfile.ZipFile):
        for member in archive.infolist():
            mode = member.external_attr >> 16 if member.create_system == 3 else 0
            directory = member.is_dir()
            expected_type = stat.S_IFDIR if directory else stat.S_IFREG
            if (
                stat.S_IFMT(mode) not in (0, expected_type)
                or member.flag_bits & 1
                or "\x00" in member.orig_filename
            ):
                raise BuildError(f"Unsupported source distribution member: {member.orig_filename!r}")
            yield (
                member.orig_filename, member.file_size, mode, directory,
                partial(archive.open, member),
            )
    else:
        for member in archive:
            if not (member.isfile() or member.isdir()):
                raise BuildError(f"Unsupported source distribution member: {member.name!r}")
            yield (
                member.name, member.size, member.mode, member.isdir(),
                partial(archive.extractfile, member),
            )


def _extract(content: bytes, filename: str, destination: Path, *, require_pkg_info: bool = True) -> Path:
    is_zip = filename.endswith(".zip")
    root = filename[:-4] if is_zip else filename.removesuffix(".tar.gz")
    members = set()
    spelling = {}
    size = 0
    try:
        stream = io.BytesIO(content)
        with (zipfile.ZipFile(stream) if is_zip else tarfile.open(fileobj=stream, mode="r|gz")) as archive:
            for filename_in_archive, member_size, mode, directory, open_member in _archive_members(archive):
                name = PurePosixPath(filename_in_archive)
                size += member_size
                if (
                    name.is_absolute() or not name.parts or name.parts[0] != root
                    or ".." in name.parts or "\\" in filename_in_archive or name in members
                    or member_size < 0 or size > _EXPANDED_LIMIT or len(members) >= _ENTRY_LIMIT
                    or (name.parts[-1] == "PKG-INFO" and member_size > 4 * 1024**2)
                ):
                    raise BuildError(f"Unsupported source distribution member: {filename_in_archive!r}")
                if os.name == "nt":
                    for part in name.parts:
                        validate_windows_component(part)
                    for path in (*name.parents, name):
                        text = path.as_posix()
                        if spelling.setdefault(text.casefold(), text) != text:
                            raise BuildError(f"Conflicting Windows source path: {filename_in_archive!r}")
                members.add(name)
                target = destination.joinpath(*name.parts)
                if directory:
                    target.mkdir(parents=True, exist_ok=True)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with open_member() as source, target.open("xb") as out:
                        shutil.copyfileobj(source, out)
                    target.chmod(0o644 | mode & 0o111)
    except (tarfile.TarError, zipfile.BadZipFile, zlib.error, OSError, NotImplementedError) as error:
        raise BuildError(f"Cannot safely extract source distribution {filename}: {error}") from error
    project = destination / root
    for required in (("PKG-INFO", "pyproject.toml") if require_pkg_info else ("pyproject.toml",)):
        if not (project / required).is_file():
            raise BuildError(f"Source distribution {filename} lacks {required}")
    return project


def prepare_git(reference: GitReference, client: PyPISimpleClient, name: str) -> SourceWheelFile:
    chain = _ACTIVE_SOURCES.get()
    if name in chain:
        raise BuildError(f"Git source build dependency cycle: {' -> '.join((*chain, name))}")
    token = _ACTIVE_SOURCES.set((*chain, name))
    try:
        with tempfile.TemporaryDirectory(prefix="evok-git-source-") as temporary:
            state = Path(temporary).resolve()
            content = archive_commit(reference, state, limit=_ARCHIVE_LIMIT)
            directory = _extract(content, "source.tar.gz", state / "unpacked", require_pkg_info=False)
            project, _, backend_path = _load_backend(directory)
            artifact, identity, _, _ = _build(
                project, state / "build", client.index_url, backend_path, "wheel", None,
                _WorkspaceBuilds(project, state / "workspace", client.index_url), (name,),
            )
            if identity[0] != name:
                raise BuildError(f"Git source metadata does not identify {name}")
            source = GitBuildSource(reference.url, reference.commit, hashlib.sha256(content).hexdigest())
            return _cached_wheel(artifact, source, reference.url, True, client)
    finally:
        _ACTIVE_SOURCES.reset(token)


def prepare_sdist(
    source: SdistFile, client: PyPISimpleClient, name: str, version: BitPackedVersion, *,
    direct: bool,
) -> SourceWheelFile:
    chain = _ACTIVE_SOURCES.get()
    if name in chain:
        raise BuildError(f"Source build dependency cycle: {' -> '.join((*chain, name))}")
    token = _ACTIVE_SOURCES.set((*chain, name))
    try:
        content = _verified_read(client, source.url, source.sha256, _ARCHIVE_LIMIT)
        with tempfile.TemporaryDirectory(prefix="evok-source-") as temporary:
            state = Path(temporary).resolve()
            directory = _extract(content, source.filename, state / "source")
            metadata = parse_metadata_bytes((directory / "PKG-INFO").read_bytes())
            if (canonical_name(metadata.name), BitPackedVersion(metadata.version)) != (name, version):
                raise BuildError(f"Source distribution metadata differs from {source.filename}")
            project, _, backend_path = _load_backend(directory)
            artifact, identity, _, _ = _build(
                project, state / "build", client.index_url, backend_path, "wheel", None,
                _WorkspaceBuilds(project, state / "workspace", client.index_url), (name,),
            )
            if identity != (name, version):
                raise BuildError(f"Built wheel identity differs from {source.filename}")
            return _cached_wheel(artifact, source, source.url, direct, client)
    finally:
        _ACTIVE_SOURCES.reset(token)
