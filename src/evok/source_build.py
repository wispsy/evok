"""Stage a verified source distribution and build it through isolated hooks."""

import hashlib
import io
import shutil
import tarfile
import tempfile
from contextvars import ContextVar
from pathlib import Path, PurePosixPath

from evok.artifact_cache import ArtifactCache
from evok.declared_build import BuildError, _build, _load_backend, _WorkspaceBuilds
from evok.index import SdistFile, SourceWheelFile, _verified_read, _wheel_metadata
from evok.metadata import PyPISimpleClient, parse_metadata_bytes
from evok.pep440 import BitPackedVersion
from evok.resolver import canonical_name

_ARCHIVE_LIMIT = 64 * 1024**2
_EXPANDED_LIMIT = 512 * 1024**2
_ENTRY_LIMIT = 20_000
_ACTIVE_SOURCES: ContextVar[tuple[str, ...]] = ContextVar("active_source_builds", default=())


def _extract(content: bytes, filename: str, destination: Path) -> Path:
    root = filename.removesuffix(".tar.gz")
    members = set()
    size = 0
    try:
        with tarfile.open(fileobj=io.BytesIO(content), mode="r|gz") as archive:
            for member in archive:
                name = PurePosixPath(member.name)
                size += member.size
                if (
                    name.is_absolute() or not name.parts or name.parts[0] != root
                    or ".." in name.parts or "\\" in member.name or name in members
                    or member.size < 0 or size > _EXPANDED_LIMIT or len(members) >= _ENTRY_LIMIT
                    or not (member.isfile() or member.isdir())
                    or (name.parts[-1] == "PKG-INFO" and member.size > 4 * 1024**2)
                ):
                    raise BuildError(f"Unsupported source distribution member: {member.name!r}")
                members.add(name)
                target = destination.joinpath(*name.parts)
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with archive.extractfile(member) as source, target.open("xb") as out:
                        shutil.copyfileobj(source, out)
                    target.chmod(0o644 | member.mode & 0o111)
    except (tarfile.TarError, OSError) as error:
        raise BuildError(f"Cannot safely extract source distribution {filename}: {error}") from error
    project = destination / root
    for required in ("PKG-INFO", "pyproject.toml"):
        if not (project / required).is_file():
            raise BuildError(f"Source distribution {filename} lacks {required}")
    return project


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
            data = artifact.path.read_bytes()
            digest = hashlib.sha256(_wheel_metadata(data)).hexdigest()
            wheel = SourceWheelFile(
                artifact.path.name, source.url, artifact.sha256, digest, direct,
                source=source, build_requirements=artifact.requirements,
            )
            ArtifactCache().fetch(wheel.sha256, limit=_ARCHIVE_LIMIT, label=wheel.filename, download=lambda: data)
            wheel.download(client)
            return wheel
    finally:
        _ACTIVE_SOURCES.reset(token)
