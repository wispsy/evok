"""Verified Python Build Standalone release records."""

import json
import os
import re
import stat
from dataclasses import asdict, dataclass
from pathlib import Path

from evok.filesystem import open_regular
from evok.metadata import PyPISimpleClient

_RELEASE_URL = "https://github.com/astral-sh/python-build-standalone/releases/download"
_RELEASE_API = "https://api.github.com/repos/astral-sh/python-build-standalone/releases"
_TAG = re.compile(r"[0-9]{8}")
_VERSION = r"3\.(?:1[1-9]|[2-9][0-9])\.(?:0|[1-9][0-9]{0,3})"
_SELECTOR = re.compile(r"3\.(?:1[1-9]|[2-9][0-9])(?:\.(?:0|[1-9][0-9]{0,3}))?")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_METADATA_LIMIT = 8 * 1024 * 1024
_CACHE_LIMIT = 2 * 1024 * 1024
_DISCOVERY_PAGE_SIZE = 5
_DISCOVERY_PAGES = 5
_GITHUB_JSON = "application/vnd.github+json"

HOST_VARIANTS = {
    ("linux", "x86_64"): "x86_64-unknown-linux-gnu",
    ("darwin", "arm64"): "aarch64-apple-darwin",
    ("win32", "amd64"): "x86_64-pc-windows-msvc",
}
_VARIANTS = (*HOST_VARIANTS.values(), "x86_64-pc-windows-msvc-shared")
_ASSET_NAME = re.compile(
    rf"cpython-(?P<version>{_VERSION})\+(?P<tag>[0-9]{{8}})-"
    rf"(?P<variant>{'|'.join(_VARIANTS)})-install_only\.tar\.gz"
)


@dataclass(frozen=True)
class PythonRelease:
    version: str
    variant: str
    sha256: str
    size: int
    tag: str = "20261215"

    @property
    def host_variant(self) -> str:
        return self.variant.removesuffix("-shared")

    @property
    def key(self) -> tuple[str, str]:
        return self.version, self.host_variant

    @property
    def url(self) -> str:
        filename = f"cpython-{self.version}%2B{self.tag}-{self.variant}-install_only.tar.gz"
        return f"{_RELEASE_URL}/{self.tag}/{filename}"

    @property
    def executable(self) -> Path:
        if self.host_variant.endswith("-windows-msvc"):
            return Path("python.exe")
        return Path("bin") / f"python{self.series}"

    @property
    def series(self) -> str:
        return self.version.rsplit(".", 1)[0]

    @property
    def version_key(self) -> tuple[int, ...]:
        return tuple(map(int, self.version.split(".")))


# Sizes and SHA-256 digests from the upstream 20261215 release assets.
BUNDLED_RELEASES = (
    PythonRelease(
        "3.11.18", "x86_64-unknown-linux-gnu",
        "ef9f5f57239a37e2b2cb0d8b46224e0d42726a6cf052eb66031674138bc35388", 44991897,
    ),
    PythonRelease(
        "3.11.18", "aarch64-apple-darwin",
        "d9fcb9ccd4e3bc66bc775bdf595789bc5bd1a12716d2742a0f071e7f8502446f", 24648928,
    ),
    PythonRelease(
        "3.11.18", "x86_64-pc-windows-msvc",
        "5a58e2f6b1dae96d8c6494b9d6452ef428498a6513a6097a157a6569f7aeb489", 49197934,
    ),
    PythonRelease(
        "3.12.16", "x86_64-unknown-linux-gnu",
        "bcf13b51a5db1de95ae4e72498c0d46f14dd79a7fee55b58cb7f4166687b9093", 59846364,
    ),
    PythonRelease(
        "3.12.16", "aarch64-apple-darwin",
        "8f49cf65aeaf5f9e412ba809c8fd298bdd062e51995dcbe68fc566d70495ead4", 22885300,
    ),
    PythonRelease(
        "3.12.16", "x86_64-pc-windows-msvc",
        "b5bd28026facbca690b9bd546d98e638a1fa9351298de0896f0d31073c4e7a81", 47572318,
    ),
    PythonRelease(
        "3.13.18", "x86_64-unknown-linux-gnu",
        "f047c0214cc4e037b2189b0d48be9e499bb51d8342fe981d4584b2e1414f9740", 67613864,
    ),
    PythonRelease(
        "3.13.18", "aarch64-apple-darwin",
        "181427362c2020b901e316118aecf7f1c8960a5cba34981c597e2dde35b01793", 23102466,
    ),
    PythonRelease(
        "3.13.18", "x86_64-pc-windows-msvc",
        "92289fa6f7d1a60d0f2d16518af4e18061a6a2f9408876ff8b74a7c7e87c212b", 48533034,
    ),
    PythonRelease(
        "3.14.11", "x86_64-unknown-linux-gnu",
        "a4077fcbc4043af06bde0e6739bacc660dcbacb52d39d0f69287031f6113d018", 68364258,
    ),
    PythonRelease(
        "3.14.11", "aarch64-apple-darwin",
        "1484d8e95022ead98930a7adb668a33f318c23e99ac148b416d8b9c31f37fcd9", 24283713,
    ),
    PythonRelease(
        "3.14.11", "x86_64-pc-windows-msvc",
        "39653187e85c3a2adb2367e20129da5f8a643625ff2d4b39296d865d9ce088e9", 51811021,
    ),
)


def _valid_size(size: object) -> bool:
    return type(size) is int and 0 < size <= 512 * 1024 * 1024


def read_inventory(path: Path) -> tuple[PythonRelease, ...]:
    try:
        with os.fdopen(open_regular(path), "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError("Expected a regular file")
            data = stream.read(_CACHE_LIMIT + 1)
        if len(data) > _CACHE_LIMIT:
            raise ValueError("Inventory exceeds its size limit")
        payload = json.loads(data)
        if not isinstance(payload, dict) or payload.get("schema") != 1:
            raise ValueError("Unsupported inventory format")
        entries = payload.get("releases")
        if not isinstance(entries, list):
            raise TypeError("Expected a list of releases")
        releases = {}
        for entry in entries:
            if not isinstance(entry, dict) or set(entry) != {
                "version", "variant", "sha256", "size", "tag",
            }:
                raise ValueError("Invalid release record")
            release = PythonRelease(**entry)
            if (
                not all(isinstance(value, str) for value in (
                    release.version, release.variant, release.sha256, release.tag,
                ))
                or not re.fullmatch(_VERSION, release.version)
                or release.variant not in _VARIANTS
                or not _SHA256.fullmatch(release.sha256)
                or not _TAG.fullmatch(release.tag)
                or not _valid_size(release.size)
                or release.key in releases
            ):
                raise ValueError("Invalid or duplicate release record")
            releases[release.key] = release
        return tuple(releases.values())
    except FileNotFoundError:
        return ()
    except (OSError, TypeError, ValueError, RecursionError) as error:
        raise ValueError(f"Cannot read managed Python inventory at {path}: {error}") from error


def inventory_bytes(releases: tuple[PythonRelease, ...]) -> bytes:
    data = json.dumps({"schema": 1, "releases": [asdict(release) for release in releases]}).encode()
    if len(data) > _CACHE_LIMIT:
        raise ValueError("Managed Python inventory exceeds its size limit")
    return data


def _legacy_checksums(client: PyPISimpleClient, tag: str) -> dict[str, str]:
    data = client.read(f"{_RELEASE_URL}/{tag}/SHA256SUMS", limit=1024 * 1024)
    checksums = {}
    for line in data.decode("ascii").splitlines():
        parts = line.split(maxsplit=1)
        if len(parts) == 2 and _SHA256.fullmatch(parts[0]):
            name = parts[1].removeprefix("*")
            if checksums.setdefault(name, parts[0]) != parts[0]:
                raise ValueError(f"Conflicting checksums in upstream Python release {tag}")
    return checksums


def _release_records(
    client: PyPISimpleClient, payload: object, expected_tag: str | None = None,
) -> tuple[PythonRelease, ...]:
    if not isinstance(payload, dict):
        raise TypeError("Invalid Python Build Standalone release metadata")
    tag = payload.get("tag_name")
    assets = payload.get("assets")
    if (
        not isinstance(tag, str) or not _TAG.fullmatch(tag)
        or (expected_tag is not None and tag != expected_tag)
        or payload.get("draft") is not False or payload.get("prerelease") is not False
        or not isinstance(assets, list)
    ):
        raise ValueError("Expected a stable Python Build Standalone release")
    checksums = None
    has_checksum_file = any(
        isinstance(asset, dict) and asset.get("name") == "SHA256SUMS" for asset in assets
    )
    releases = {}
    for asset in assets:
        if not isinstance(asset, dict) or not isinstance(asset.get("name"), str):
            raise TypeError(f"Invalid asset metadata in upstream Python release {tag}")
        name = asset["name"]
        match = _ASSET_NAME.fullmatch(name)
        if match is None:
            continue
        size = asset.get("size")
        if tag != match["tag"] or not _valid_size(size):
            raise ValueError(f"Invalid archive identity in upstream Python release {tag}")
        digest = asset.get("digest")
        if digest is None:
            if has_checksum_file and checksums is None:
                checksums = _legacy_checksums(client, tag)
            sha256 = checksums.get(name) if checksums is not None else None
            if sha256 is None:
                continue
        elif isinstance(digest, str) and digest.startswith("sha256:"):
            sha256 = digest.removeprefix("sha256:")
        else:
            raise ValueError(f"Invalid archive digest in upstream Python release {tag}")
        if not _SHA256.fullmatch(sha256):
            raise ValueError(f"Invalid archive digest in upstream Python release {tag}")
        release = PythonRelease(match["version"], match["variant"], sha256, size, tag)
        if releases.setdefault(release.key, release) != release:
            raise ValueError(f"Conflicting archives in upstream Python release {tag}")
    return tuple(releases.values())


def upstream_releases(tag: str | None = None) -> tuple[PythonRelease, ...]:
    if tag is not None and not _TAG.fullmatch(tag):
        raise ValueError("Python release tag must have the form YYYYMMDD")
    client = PyPISimpleClient()
    endpoint = "latest" if tag is None else f"tags/{tag}"
    data = client.read(
        f"{_RELEASE_API}/{endpoint}", limit=_METADATA_LIMIT, accept=_GITHUB_JSON,
    )
    try:
        releases = _release_records(client, json.loads(data), tag)
    except (TypeError, RecursionError) as error:
        raise ValueError(f"Invalid upstream Python release metadata: {error}") from error
    if not releases:
        raise ValueError("Upstream release contains no supported CPython archives with SHA-256")
    return releases


def _matches_asset(asset: object, version: str, host_variant: str) -> bool:
    if not isinstance(asset, dict) or not isinstance(asset.get("name"), str):
        return False
    match = _ASSET_NAME.fullmatch(asset["name"])
    return (
        match is not None
        and match["variant"].removesuffix("-shared") == host_variant
        and version in (match["version"], match["version"].rsplit(".", 1)[0])
    )


def discover_releases(version: str, host_variant: str) -> tuple[PythonRelease, ...]:
    """Find a verified host release in recent upstream bundles."""
    if not _SELECTOR.fullmatch(version):
        return ()
    client = PyPISimpleClient()
    for page in range(1, _DISCOVERY_PAGES + 1):
        url = f"{_RELEASE_API}?per_page={_DISCOVERY_PAGE_SIZE}&page={page}"
        data = client.read(url, limit=2 * _METADATA_LIMIT, accept=_GITHUB_JSON)
        try:
            bundles = json.loads(data)
            if not isinstance(bundles, list) or len(bundles) > _DISCOVERY_PAGE_SIZE:
                raise ValueError("Expected a page of Python Build Standalone releases")
            for bundle in bundles:
                if (
                    not isinstance(bundle, dict) or bundle.get("draft") is not False
                    or bundle.get("prerelease") is not False
                ):
                    continue
                assets = bundle.get("assets")
                if isinstance(assets, list) and any(
                    _matches_asset(asset, version, host_variant) for asset in assets
                ):
                    releases = _release_records(client, bundle)
                    if any(
                        release.host_variant == host_variant
                        and version in (release.version, release.series)
                        for release in releases
                    ):
                        return releases
        except (TypeError, RecursionError) as error:
            raise ValueError(f"Invalid upstream Python release metadata: {error}") from error
        if len(bundles) < _DISCOVERY_PAGE_SIZE:
            break
    return ()
