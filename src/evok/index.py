"""Resolve compatible Python wheels from a JSON Simple package index."""

from __future__ import annotations

import hashlib
import io
import os
import re
import stat
import tomllib
import zipfile
from collections.abc import Mapping
from dataclasses import dataclass, replace
from functools import cached_property
from pathlib import Path
from urllib.parse import unquote, urljoin, urlsplit

from evok.artifact_cache import ArtifactCache
from evok.filesystem import open_regular
from evok.git_source import GitBuildSource, GitReference
from evok.metadata import PyPISimpleClient, _validate_index_url, parse_metadata_bytes
from evok.pep440 import BitPackedVersion
from evok.resolver import (
    Candidate,
    CandidateUnavailable,
    MarkerCheck,
    Requirement,
    canonical_name,
    split_marker,
)
from evok.targets import ResolutionTarget, TargetContext
from evok.wheel_tags import WheelName

_METADATA_LIMIT = 2 * 1024**2
_WHEEL_LIMIT = 64 * 1024**2


def _sha256(hashes: object) -> str | None:
    digest = hashes.get("sha256") if isinstance(hashes, dict) else None
    if isinstance(digest, str) and re.fullmatch(r"[0-9a-fA-F]{64}", digest):
        return digest.lower()
    return None


def _verified_read(client: PyPISimpleClient, url: str, digest: str, limit: int) -> bytes:
    content = client.read(url, limit=limit)
    if hashlib.sha256(content).hexdigest() != digest:
        raise ValueError(f"SHA256 mismatch for {urlsplit(url).path.rsplit('/', 1)[-1]}")
    return content


def _wheel_metadata(content: bytes) -> bytes:
    with zipfile.ZipFile(io.BytesIO(content)) as wheel:
        entries = [
            info
            for info in wheel.infolist()
            if info.filename.count("/") == 1 and info.filename.endswith(".dist-info/METADATA")
        ]
        if len(entries) != 1 or entries[0].file_size > _METADATA_LIMIT:
            raise ValueError("Wheel must contain one bounded .dist-info/METADATA entry")
        return wheel.read(entries[0])


@dataclass(frozen=True)
class WheelFile:
    """The selected index artifact and its expected SHA256."""

    filename: str
    url: str
    sha256: str
    metadata_sha256: str | None = None
    direct: bool = False
    index_url: str | None = None

    def download(self, client: PyPISimpleClient) -> bytes:
        setting = os.environ.get("EVOK_MAX_WHEEL_BYTES", str(_WHEEL_LIMIT))
        try:
            limit = int(setting)
        except ValueError:
            raise ValueError("EVOK_MAX_WHEEL_BYTES must be a positive integer") from None
        if limit < 1:
            raise ValueError("EVOK_MAX_WHEEL_BYTES must be a positive integer")
        content = ArtifactCache().fetch_stream(
            self.sha256,
            limit=limit,
            label=self.filename,
            download=lambda: client.open_response(self.url),
        )
        if self.metadata_sha256 is not None:
            actual = hashlib.sha256(_wheel_metadata(content)).hexdigest()
            if actual != self.metadata_sha256:
                raise ValueError(
                    f"Wheel metadata differs from resolution metadata for {self.filename}"
                )
        return content

    def read_metadata(self, client: PyPISimpleClient) -> bytes:
        if self.direct or self.metadata_sha256 is None:
            return _wheel_metadata(self.download(client))
        url = urlsplit(self.url)
        metadata_url = url._replace(path=url.path + ".metadata").geturl()
        return _verified_read(client, metadata_url, self.metadata_sha256, _METADATA_LIMIT)


def sdist_version(filename: str, name: str) -> BitPackedVersion | None:
    match = re.fullmatch(r"([A-Za-z0-9._+!-]+)(?:\.tar\.gz|\.zip)", filename)
    if match is None:
        return None
    distribution, sep, version = match[1].rpartition("-")
    if not sep or canonical_name(distribution) != name:
        return None
    try:
        return BitPackedVersion(version)
    except ValueError:
        return None


@dataclass(frozen=True)
class SdistFile:
    filename: str
    url: str
    sha256: str


@dataclass(frozen=True)
class DirectoryBuildSource:
    path: str
    sha256: str


@dataclass(frozen=True, kw_only=True)
class SourceWheelFile(WheelFile):
    source: SdistFile | DirectoryBuildSource | GitBuildSource
    build_requirements: tuple[tuple[str, str], ...]

    def download(self, client: PyPISimpleClient) -> bytes:
        def missing():
            raise ValueError(
                f"Verified generated wheel {self.filename} is absent from the artifact cache; run ev lock"
            )

        content = ArtifactCache().fetch(
            self.sha256, limit=_WHEEL_LIMIT, label=self.filename, download=missing,
        )
        if self.metadata_sha256 != hashlib.sha256(_wheel_metadata(content)).hexdigest():
            raise ValueError(f"Wheel metadata differs from source resolution for {self.filename}")
        return content

    def read_metadata(self, client: PyPISimpleClient) -> bytes:
        return _wheel_metadata(self.download(client))


@dataclass(frozen=True)
class LocalWheelSource:
    """A declared wheel path and digest anchored to the lock's project root."""

    path: str
    sha256: str

    @property
    def filename(self) -> str:
        return Path(self.path).name

    def locate(self, root: Path, name: str) -> Path:
        return _locate_local(self.path, root, name, "wheel")


@dataclass(frozen=True)
class LocalDirectorySource:
    path: str
    editable: bool = False

    def locate(self, root: Path, name: str) -> Path:
        source = _locate_local(self.path, root, name, "source directory")
        if not source.is_dir() or not (source / "pyproject.toml").is_file():
            raise ValueError(f"Local source for {name} needs a directory containing pyproject.toml")
        if source == root or root.is_relative_to(source):
            raise ValueError(f"Local source for {name} includes the lock root")
        return source


def _locate_local(path: str, root: Path, name: str, kind: str) -> Path:
    mapping = root / ".evok" / "source-map.toml"
    try:
        with mapping.open("rb") as stream:
            overrides = tomllib.load(stream)
    except FileNotFoundError:
        overrides = {}
    override = overrides.get(name)
    if override is not None and (not isinstance(override, str) or not Path(override).is_absolute()):
        raise ValueError(f"Source map for {name} must specify an absolute path")
    declared = Path(path)
    selected = Path(override) if override is not None else root / declared
    try:
        resolved = selected.resolve(strict=True)
    except FileNotFoundError as error:
        raise ValueError(f"Local {kind} for {name} is missing: {selected}; supply a source map") from error
    if (
        override is None and not declared.is_absolute() and ".." not in declared.parts
        and not resolved.is_relative_to(root)
    ):
        raise ValueError(f"Local {kind} for {name} escapes the project root")
    return resolved


@dataclass(frozen=True, kw_only=True)
class LocalWheelFile(WheelFile):
    """The portable source identity and the currently resolved physical wheel path."""

    source: LocalWheelSource
    path: Path | None = None

    @classmethod
    def select(cls, source: LocalWheelSource, root: Path, name: str) -> LocalWheelFile:
        path = source.locate(root, name)
        return cls(source.filename, path.as_uri(), source.sha256, direct=True, source=source, path=path)

    def download(self, client: PyPISimpleClient) -> bytes:
        if self.path is None:
            raise ValueError(f"No local source path resolved for {self.filename}")
        descriptor = open_regular(self.path)
        with os.fdopen(descriptor, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > _WHEEL_LIMIT:
                raise ValueError(f"Expected a bounded regular wheel file: {self.path}")
            content = stream.read(_WHEEL_LIMIT + 1)
        if len(content) > _WHEEL_LIMIT or hashlib.sha256(content).hexdigest() != self.sha256:
            raise ValueError(f"SHA256 mismatch for local wheel {self.filename}")
        if self.metadata_sha256 is not None:
            actual = hashlib.sha256(_wheel_metadata(content)).hexdigest()
            if actual != self.metadata_sha256:
                raise ValueError(f"Wheel metadata differs from resolution metadata for {self.filename}")
        return content


@dataclass(kw_only=True)
class WheelCandidate(Candidate):
    """An index candidate with enough information to fetch its exact wheel."""

    wheel: WheelFile
    _client: PyPISimpleClient
    _context: TargetContext
    raw_requirements: tuple[str, ...] = ()
    use_archive: bool = False

    def requirements_for(self, extras: frozenset[str], applies: MarkerCheck) -> list[Requirement]:
        dependencies = []
        contexts = ("", *sorted(extras))
        try:
            for declaration in self.raw_requirements:
                _, marker = split_marker(declaration)
                if marker is None or any(applies(marker, extra) for extra in contexts):
                    dependencies.append(Requirement.parse(declaration))
        except ValueError as error:
            raise CandidateUnavailable(f"{self}: {error}") from error
        return dependencies

    @cached_property
    def _resolved(self) -> WheelCandidate:
        raw = (
            _wheel_metadata(self.wheel.download(self._client))
            if self.use_archive
            else self.wheel.read_metadata(self._client)
        )
        metadata = parse_metadata_bytes(raw)
        if (
            canonical_name(metadata.name) != self.name
            or BitPackedVersion(metadata.version) != self.version
        ):
            raise ValueError(f"Wheel metadata identity differs from {self.wheel.filename}")
        if metadata.requires_python and not self._context.allows_python(metadata.requires_python):
            raise CandidateUnavailable(f"{self} requires Python {metadata.requires_python}")
        wheel = replace(self.wheel, metadata_sha256=hashlib.sha256(raw).hexdigest())
        candidate = replace(
            self,
            wheel=wheel,
            provides_extras=frozenset(map(canonical_name, metadata.provides_extra)),
            raw_requirements=tuple(metadata.requires_dist),
        )
        return replace(
            candidate, dependencies=candidate.requirements_for(frozenset(), self._context.applies)
        )

    def prepare(self) -> WheelCandidate:
        return self._resolved


@dataclass(kw_only=True)
class _SdistCandidate(Candidate):
    source: SdistFile
    client: PyPISimpleClient
    context: TargetContext
    index_url: str | None = None

    @cached_property
    def _resolved(self) -> WheelCandidate:
        from evok.source_build import prepare_sdist

        if self.context.target != ResolutionTarget.current():
            raise CandidateUnavailable("Source distributions must be built on the target interpreter")
        wheel = prepare_sdist(
            self.source, self.client, self.name, self.version, direct=self.direct_url is not None,
        )
        wheel = replace(wheel, index_url=self.index_url)
        return WheelCandidate(
            self.name, self.version, direct_url=self.direct_url,
            wheel=wheel, _client=self.client, _context=self.context,
        ).prepare()

    def prepare(self) -> WheelCandidate:
        return self._resolved


class PyPIProvider:
    """Expose indexed compatible wheels to Evok's backtracking resolver."""

    def __init__(
        self,
        index_url: str = "https://pypi.org/simple/",
        *,
        context: TargetContext | None = None,
        locked_wheels: tuple[WheelFile, ...] | None = None,
        allow_new_wheels: bool = False,
        indexes: Mapping[str, str] | None = None,
        index_sources: Mapping[str, str] | None = None,
        wheels_only: bool = False,
    ) -> None:
        self.client = PyPISimpleClient(index_url)
        self.context = context or TargetContext(ResolutionTarget.current())
        self.host = self.context.target.tags
        self._packages: dict[str, list[Candidate]] = {}
        self._direct: dict[tuple[str, str], Candidate] = {}
        self._allow_new_wheels = allow_new_wheels
        self._wheels_only = wheels_only
        self._indexes = {name: PyPISimpleClient(url) for name, url in (indexes or {}).items()}
        self._index_sources = dict(index_sources or {})
        for package, source in self._index_sources.items():
            if source not in self._indexes:
                raise ValueError(f"Unknown index {source!r} for {package}")

        self._locked: dict[str, WheelFile] | None = None
        if locked_wheels is not None:
            self._locked = {}
            for wheel in locked_wheels:
                parsed = WheelName.parse(wheel.filename)
                if parsed is None:
                    raise ValueError(f"Invalid locked wheel filename: {wheel.filename}")
                name = canonical_name(parsed.distribution)
                if name in self._locked:
                    raise ValueError(f"Duplicate locked wheels for {name}")
                self._locked[name] = wheel

    @property
    def requires_locked_wheels(self) -> bool:
        return self._locked is not None and not self._allow_new_wheels

    def locked_wheel(self, name: str) -> WheelFile | None:
        return self._locked.get(name) if self._locked is not None else None

    def get_candidates(self, package_name: str) -> list[Candidate]:
        name = canonical_name(package_name)
        if name not in self._packages:
            if self._locked is None or (self._allow_new_wheels and name not in self._locked):
                self._packages[name] = self._fetch_candidates(name)
            else:
                candidate = self._locked_candidate(name, self._locked.get(name))
                self._packages[name] = [candidate] if candidate else []
        return self._packages[name]

    def _locked_candidate(self, name: str, wheel: WheelFile | None) -> Candidate | None:
        if wheel is None or wheel.direct:
            return None
        parsed = WheelName.parse(wheel.filename)
        if parsed is None or self.host.preference(parsed.tags) is None:
            return None
        if name in self._index_sources:
            expected = self._indexes[self._index_sources[name]].index_url
            if (wheel.index_url or self.client.index_url) != expected:
                raise CandidateUnavailable(f"Locked wheel for {name} comes from a different index")
        return WheelCandidate(
            name,
            BitPackedVersion(parsed.version),
            wheel=wheel,
            _client=PyPISimpleClient(wheel.index_url) if wheel.index_url else self.client,
            _context=self.context,
            use_archive=True,
        )

    def get_direct_candidate(self, name: str, reference: str) -> Candidate:
        if self._wheels_only:
            raise CandidateUnavailable(f"Expected an index wheel for {name}")
        key = (name, reference)
        if key not in self._direct:
            if reference.startswith("git+"):
                self._direct[key] = self._git_candidate(name, reference)
                return self._direct[key]
            location = urlsplit(reference)
            url = location._replace(fragment="").geturl()
            digest = re.fullmatch(r"sha256=([0-9a-fA-F]{64})", location.fragment)
            filename = unquote(location.path.rsplit("/", 1)[-1])
            wheel_name = WheelName.parse(filename)
            try:
                _validate_index_url(url)
            except ValueError as error:
                raise CandidateUnavailable(
                    f"Invalid direct wheel URL for {name}: {error}"
                ) from error
            if digest is not None and (version := sdist_version(filename, name)) is not None:
                source = SdistFile(filename, url, digest[1].lower())
                locked = self.locked_wheel(name)
                if locked is not None or self.requires_locked_wheels:
                    if not isinstance(locked, SourceWheelFile) or not locked.direct or locked.source != source:
                        raise CandidateUnavailable(f"Direct source for {name} is absent from the snapshot")
                    self._direct[key] = WheelCandidate(
                        name, version, direct_url=reference,
                        wheel=locked, _client=self.client, _context=self.context,
                    )
                else:
                    self._direct[key] = _SdistCandidate(
                        name, version, direct_url=reference, source=source,
                        client=self.client, context=self.context,
                    )
                return self._direct[key]
            if digest is None or wheel_name is None:
                raise CandidateUnavailable(
                    f"Direct reference for {name} requires a wheel, .tar.gz or .zip URL and #sha256"
                )
            if (
                canonical_name(wheel_name.distribution) != name
                or self.host.preference(wheel_name.tags) is None
            ):
                raise CandidateUnavailable(
                    f"Direct wheel is incompatible with the name or target for {name}"
                )
            wheel = WheelFile(filename, url, digest[1].lower(), direct=True)
            if self._locked is not None and (name in self._locked or not self._allow_new_wheels):
                locked = self._locked.get(name)
                if locked is None or replace(locked, metadata_sha256=None) != wheel:
                    raise CandidateUnavailable(
                        f"Direct wheel for {name} is absent from the snapshot"
                    )
                wheel = locked
            self._direct[key] = WheelCandidate(
                name,
                BitPackedVersion(wheel_name.version),
                direct_url=reference,
                wheel=wheel,
                _client=self.client,
                _context=self.context,
            )
        return self._direct[key]

    def _git_candidate(self, name: str, declaration: str) -> WheelCandidate:
        from evok.source_build import prepare_git

        reference = GitReference.parse(declaration)
        locked = self.locked_wheel(name)
        if locked is not None or self.requires_locked_wheels:
            if (
                not isinstance(locked, SourceWheelFile) or not locked.direct
                or not isinstance(locked.source, GitBuildSource)
                or locked.source.reference != reference
            ):
                raise CandidateUnavailable(f"Git source for {name} differs from the snapshot")
            wheel = locked
        else:
            if self.context.target != ResolutionTarget.current():
                raise CandidateUnavailable("Git sources must be built on the target interpreter")
            wheel = prepare_git(reference, self.client, name)
        filename = WheelName.parse(wheel.filename)
        if filename is None or self.host.preference(filename.tags) is None:
            raise CandidateUnavailable(f"Git source generated an incompatible wheel: {wheel.filename}")
        return WheelCandidate(
            name, BitPackedVersion(filename.version), direct_url=declaration,
            wheel=wheel, _client=self.client, _context=self.context,
        )

    def _fetch_candidates(self, name: str) -> list[Candidate]:
        if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name):
            raise ValueError(f"Invalid package name: {name!r}")
        source = self._index_sources.get(name)
        clients = (self._indexes[source],) if source else tuple(self._indexes.values())
        for client in clients or (self.client,):
            try:
                project = client.fetch_project_info(name)
            except FileNotFoundError:
                continue
            origin = client.index_url if self._indexes else None
            return self._project_candidates(name, project, client, origin)
        return []

    def _project_candidates(
        self, name: str, project: dict, client: PyPISimpleClient, origin: str | None,
    ) -> list[Candidate]:
        project_url = urljoin(client.index_url, name + "/")
        candidates = []
        for entry in project["files"]:
            if not isinstance(entry, dict):
                raise TypeError(f"Invalid file entry for {name}")
            if entry.get("yanked", False) is not False:
                continue
            filename, location = entry.get("filename"), entry.get("url")
            if not isinstance(filename, str) or not isinstance(location, str):
                raise TypeError(f"Invalid file name or URL for {name}")
            wheel_name = WheelName.parse(filename)
            if (
                wheel_name is None and not self._wheels_only
                and (source_version := sdist_version(filename, name)) is not None
            ):
                source_digest = _sha256(entry.get("hashes"))
                requires_python = entry.get("requires-python")
                if source_digest is None or (
                    requires_python and not self.context.allows_python(requires_python)
                ):
                    continue
                source_url = urlsplit(urljoin(project_url, location))._replace(fragment="").geturl()
                source = SdistFile(filename, source_url, source_digest)
                candidate = _SdistCandidate(
                    name, source_version, source=source, client=client, context=self.context,
                    index_url=origin,
                )
                candidates.append((source_version, (), (), filename.endswith(".tar.gz"), filename, candidate))
                continue
            if wheel_name is None or canonical_name(wheel_name.distribution) != name:
                continue
            preference = self.host.preference(wheel_name.tags)
            if preference is None:
                continue
            requires_python = entry.get("requires-python")
            digest = _sha256(entry.get("hashes"))
            if digest is None or (
                requires_python and not self.context.allows_python(requires_python)
            ):
                continue
            try:
                version = BitPackedVersion(wheel_name.version)
            except ValueError:
                continue
            url = urlsplit(urljoin(project_url, location))._replace(fragment="").geturl()
            metadata_hashes = entry.get("core-metadata", entry.get("dist-info-metadata"))
            wheel = WheelFile(filename, url, digest, _sha256(metadata_hashes), index_url=origin)
            candidate = WheelCandidate(
                name, version, wheel=wheel, _client=client, _context=self.context
            )
            candidates.append((version, preference, wheel_name.build, True, filename, candidate))
        # The index may list multiple wheels for a release. Keep the preferred build first.
        candidates.sort(key=lambda entry: entry[:-1], reverse=True)
        return [entry[-1] for entry in candidates]
