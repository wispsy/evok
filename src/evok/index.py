"""Resolve universal Python wheels from a JSON Simple package index."""

from __future__ import annotations

import hashlib
import io
import platform
import re
import sys
import zipfile
from dataclasses import dataclass, replace
from functools import cached_property
from urllib.parse import urljoin, urlsplit

from evok.metadata import PyPISimpleClient, parse_metadata_bytes
from evok.pep440 import BitPackedVersion, SpecifierSet
from evok.resolver import Candidate, CandidateUnavailable, Requirement, canonical_name

_WHEEL_FILENAME = re.compile(
    r"(?P<distribution>[A-Za-z0-9_.]+)-(?P<version>[A-Za-z0-9_.!+]+)"
    r"(?:-(?P<build>[0-9][A-Za-z0-9_]*))?-(?P<python>[A-Za-z0-9.]+)-none-any\.whl"
)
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

    def download(self, client: PyPISimpleClient) -> bytes:
        content = _verified_read(client, self.url, self.sha256, _WHEEL_LIMIT)
        if self.metadata_sha256 is not None:
            actual = hashlib.sha256(_wheel_metadata(content)).hexdigest()
            if actual != self.metadata_sha256:
                raise ValueError(
                    f"Wheel metadata differs from resolution metadata for {self.filename}"
                )
        return content

    def read_metadata(self, client: PyPISimpleClient) -> bytes:
        if self.metadata_sha256 is None:
            return _wheel_metadata(self.download(client))
        url = urlsplit(self.url)
        metadata_url = url._replace(path=url.path + ".metadata").geturl()
        return _verified_read(client, metadata_url, self.metadata_sha256, _METADATA_LIMIT)


@dataclass(kw_only=True)
class WheelCandidate(Candidate):
    """An index candidate with enough information to fetch its exact wheel."""

    wheel: WheelFile
    _client: PyPISimpleClient

    @cached_property
    def _resolved(self) -> WheelCandidate:
        raw = self.wheel.read_metadata(self._client)
        metadata = parse_metadata_bytes(raw)
        if (
            canonical_name(metadata.name) != self.name
            or BitPackedVersion(metadata.version) != self.version
        ):
            raise ValueError(f"Wheel metadata identity differs from {self.wheel.filename}")
        if metadata.requires_python and not _matches_python(metadata.requires_python):
            raise CandidateUnavailable(f"{self} requires Python {metadata.requires_python}")
        dependencies = []
        try:
            for declared in metadata.requires_dist:
                dependency = Requirement.for_current_environment(declared)
                if dependency is not None:
                    dependencies.append(dependency)
        except ValueError as error:
            raise CandidateUnavailable(f"{self}: {error}") from error
        wheel = replace(self.wheel, metadata_sha256=hashlib.sha256(raw).hexdigest())
        return replace(self, dependencies=dependencies, wheel=wheel)

    def prepare(self) -> WheelCandidate:
        return self._resolved


def _matches_python(specifier: str) -> bool:
    return SpecifierSet(specifier).contains(platform.python_version(), prereleases=True)


class PyPIProvider:
    """Expose indexed universal wheels to Evok's backtracking resolver."""

    def __init__(self, index_url: str = "https://pypi.org/simple/") -> None:
        self.client = PyPISimpleClient(index_url)
        self._packages: dict[str, list[Candidate]] = {}

    def get_candidates(self, package_name: str) -> list[Candidate]:
        name = canonical_name(package_name)
        if name not in self._packages:
            self._packages[name] = self._fetch_candidates(name)
        return self._packages[name]

    def _fetch_candidates(self, name: str) -> list[Candidate]:
        if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name):
            raise ValueError(f"Invalid package name: {name!r}")
        try:
            project = self.client.fetch_project_info(name)
        except FileNotFoundError:
            return []
        project_url = urljoin(self.client.index_url, name + "/")
        python_tags = {"py3", f"py3{sys.version_info.minor}"}
        candidates = []
        for entry in project["files"]:
            if not isinstance(entry, dict):
                raise TypeError(f"Invalid file entry for {name}")
            if entry.get("yanked", False) is not False:
                continue
            filename, location = entry.get("filename"), entry.get("url")
            if not isinstance(filename, str) or not isinstance(location, str):
                raise TypeError(f"Invalid file name or URL for {name}")
            match = _WHEEL_FILENAME.fullmatch(filename)
            if match is None or canonical_name(match["distribution"]) != name:
                continue
            if not python_tags.intersection(match["python"].split(".")):
                continue
            requires_python = entry.get("requires-python")
            digest = _sha256(entry.get("hashes"))
            if digest is None or (requires_python and not _matches_python(requires_python)):
                continue
            try:
                version = BitPackedVersion(match["version"])
            except ValueError:
                continue
            url = urlsplit(urljoin(project_url, location))._replace(fragment="").geturl()
            metadata_hashes = entry.get("core-metadata", entry.get("dist-info-metadata"))
            wheel = WheelFile(filename, url, digest, _sha256(metadata_hashes))
            candidate = WheelCandidate(name, version, wheel=wheel, _client=self.client)
            build = re.fullmatch(r"(\d+)(.*)", match["build"] or "0")
            candidates.append((version, int(build[1]), build[2], filename, candidate))
        # The index may list multiple wheels for a release. Keep the preferred build first.
        candidates.sort(key=lambda entry: entry[:-1], reverse=True)
        return [entry[-1] for entry in candidates]
