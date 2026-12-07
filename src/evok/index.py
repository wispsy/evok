"""Resolve compatible Python wheels from a JSON Simple package index."""

from __future__ import annotations

import hashlib
import io
import re
import zipfile
from dataclasses import dataclass, replace
from functools import cached_property
from urllib.parse import unquote, urljoin, urlsplit

from evok.artifact_cache import ArtifactCache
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

    def download(self, client: PyPISimpleClient) -> bytes:
        content = ArtifactCache().fetch(
            self.sha256,
            limit=_WHEEL_LIMIT,
            label=self.filename,
            download=lambda: client.read(self.url, limit=_WHEEL_LIMIT),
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


class PyPIProvider:
    """Expose indexed compatible wheels to Evok's backtracking resolver."""

    def __init__(
        self,
        index_url: str = "https://pypi.org/simple/",
        *,
        context: TargetContext | None = None,
        locked_wheels: tuple[WheelFile, ...] | None = None,
        allow_new_wheels: bool = False,
    ) -> None:
        self.client = PyPISimpleClient(index_url)
        self.context = context or TargetContext(ResolutionTarget.current())
        self.host = self.context.target.tags
        self._packages: dict[str, list[Candidate]] = {}
        self._direct: dict[tuple[str, str], Candidate] = {}
        self._allow_new_wheels = allow_new_wheels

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
        return WheelCandidate(
            name,
            BitPackedVersion(parsed.version),
            wheel=wheel,
            _client=self.client,
            _context=self.context,
            use_archive=True,
        )

    def get_direct_candidate(self, name: str, reference: str) -> Candidate:
        key = (name, reference)
        if key not in self._direct:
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
            if digest is None or wheel_name is None:
                raise CandidateUnavailable(
                    f"Direct reference for {name} requires a wheel URL and #sha256"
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

    def _fetch_candidates(self, name: str) -> list[Candidate]:
        if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name):
            raise ValueError(f"Invalid package name: {name!r}")
        try:
            project = self.client.fetch_project_info(name)
        except FileNotFoundError:
            return []
        project_url = urljoin(self.client.index_url, name + "/")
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
            wheel = WheelFile(filename, url, digest, _sha256(metadata_hashes))
            candidate = WheelCandidate(
                name, version, wheel=wheel, _client=self.client, _context=self.context
            )
            candidates.append((version, preference, wheel_name.build, filename, candidate))
        # The index may list multiple wheels for a release. Keep the preferred build first.
        candidates.sort(key=lambda entry: entry[:-1], reverse=True)
        return [entry[-1] for entry in candidates]
