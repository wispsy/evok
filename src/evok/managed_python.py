"""Install CPython from the verified release inventory."""

from __future__ import annotations

import hashlib
import json
import os
import platform
import posixpath
import shutil
import stat
import struct
import subprocess
import sys
import tarfile
import tempfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from evok.filesystem import is_redirect, open_regular, validate_windows_component
from evok.interpreters import _inspect
from evok.metadata import PyPISimpleClient
from evok.project_files import project_mutex, replace_project_file
from evok.python_releases import (
    BUNDLED_RELEASES,
    HOST_VARIANTS,
    PythonRelease,
    discover_releases,
    inventory_bytes,
    read_inventory,
    upstream_releases,
)

_CHUNK_SIZE = 256 * 1024
_RECEIPT = ".evok-python.json"
_INVENTORY_FILE = "inventory.json"


def _host_variant() -> str | None:
    machine = platform.machine().lower()
    if struct.calcsize("P") != 8:
        return None
    if sys.platform == "linux":
        try:
            libc = os.confstr("CS_GNU_LIBC_VERSION") or ""
        except (OSError, ValueError):
            return None
        if not libc.startswith("glibc "):
            return None
    if sys.platform == "win32" and machine == "x86_64":
        machine = "amd64"
    return HOST_VARIANTS.get((sys.platform, machine))


def _default_root() -> Path:
    if directory := os.environ.get("EVOK_PYTHON_DIR"):
        return Path(directory).expanduser().absolute()
    if os.name == "nt":
        data = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    else:
        data = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    return (data / "evok" / "python").absolute()


def _download(release: PythonRelease, destination: Path) -> None:
    digest = hashlib.sha256()
    size = 0
    with PyPISimpleClient().open_response(release.url) as source, destination.open("xb") as target:
        while chunk := source.read(min(_CHUNK_SIZE, release.size - size + 1)):
            size += len(chunk)
            if size > release.size:
                raise ValueError(f"Python {release.version} archive exceeds its recorded size")
            digest.update(chunk)
            target.write(chunk)
    if size != release.size or digest.hexdigest() != release.sha256:
        raise ValueError(f"Python {release.version} archive does not match its recorded size and SHA256")


def _extract(archive: Path, stage: Path) -> Path:
    members: dict[PurePosixPath, tarfile.TarInfo] = {}
    windows_paths: dict[str, str] = {}
    root = PurePosixPath("python")
    try:
        with tarfile.open(archive, "r|gz") as bundle:
            for member in bundle:
                path = PurePosixPath(member.name)
                if (
                    not path.is_relative_to(root) or ".." in path.parts or "\\" in member.name
                    or (path == root and not member.isdir()) or path in members
                    or not (member.isfile() or member.isdir() or member.issym())
                ):
                    raise ValueError(f"Unsupported Python archive path: {member.name!r}")
                if os.name == "nt":
                    for component in path.parts:
                        validate_windows_component(component)
                    for entry in (path, *path.parents):
                        spelling = entry.as_posix()
                        if windows_paths.setdefault(spelling.casefold(), spelling) != spelling:
                            raise ValueError(f"Conflicting Python archive path: {member.name!r}")
                members[path] = member
                destination = stage.joinpath(*path.parts)
                if member.isdir():
                    destination.mkdir(parents=True, exist_ok=True)
                elif member.isfile():
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    with bundle.extractfile(member) as source, destination.open("xb") as target:
                        shutil.copyfileobj(source, target, _CHUNK_SIZE)
                    if os.name != "nt":
                        destination.chmod(0o644 | (member.mode & 0o111))
        for path, member in members.items():
            if member.issym():
                link = member.linkname
                target = PurePosixPath(posixpath.normpath(path.parent.as_posix() + "/" + link))
                if (
                    os.name == "nt" or link.startswith("/") or "\\" in link
                    or not target.is_relative_to(root)
                    or target not in members or not members[target].isfile()
                ):
                    raise ValueError(f"Unsupported Python archive link: {member.name!r}")
                destination = stage.joinpath(*path.parts)
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.symlink_to(link)
    except (tarfile.TarError, EOFError) as error:
        raise ValueError("Invalid Python release archive") from error
    return stage / root


def _digest(path: Path) -> str:
    with os.fdopen(open_regular(path), "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError(f"Expected a regular file at {path}")
        return hashlib.file_digest(stream, "sha256").hexdigest()


@dataclass(frozen=True)
class InstalledPython:
    release: PythonRelease
    executable: Path


class ManagedPythons:
    """A private interpreter store with atomic activation by directory rename."""

    def __init__(self, root: Path | None = None):
        self.root = root.absolute() if root is not None else _default_root()

    def _present(self) -> bool:
        if is_redirect(self.root) or (self.root.exists() and not self.root.is_dir()):
            raise ValueError(f"Expected an ordinary managed Python directory at {self.root}")
        return self.root.is_dir()

    def available(self) -> tuple[PythonRelease, ...]:
        """List releases for the host in descending version order."""
        variant = _host_variant()
        if variant is None:
            return ()
        cached = read_inventory(self.root / _INVENTORY_FILE) if self._present() else ()
        releases = {release.key: release for release in (*cached, *BUNDLED_RELEASES)}
        return tuple(sorted(
            (release for release in releases.values() if release.host_variant == variant),
            key=lambda release: release.version_key, reverse=True,
        ))

    def refresh(self, tag: str | None = None) -> int:
        """Add verified release records while retaining existing archive identities."""
        return self._extend_inventory(upstream_releases(tag))

    def _extend_inventory(self, incoming: tuple[PythonRelease, ...]) -> int:
        if not self._present():
            self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        with project_mutex(self.root):
            path = self.root / _INVENTORY_FILE
            cached = read_inventory(path)
            known = {release.key: release for release in (*cached, *BUNDLED_RELEASES)}
            additions = []
            for release in incoming:
                previous = known.get(release.key)
                if previous is None:
                    additions.append(release)
                    known[release.key] = release
                elif previous.tag == release.tag and previous != release:
                    raise ValueError(f"Upstream archive identity changed for Python {release.version}")
            if additions:
                replace_project_file(path, inventory_bytes((*cached, *additions)))
            return len(additions)

    def _installed(
        self, release: PythonRelease, *, verify_executable: bool = True,
    ) -> InstalledPython | None:
        directory = self.root / release.version
        if is_redirect(directory):
            raise ValueError(f"Managed Python {release.version} directory is redirected")
        if not directory.exists():
            return None
        executable = directory / release.executable
        try:
            with os.fdopen(open_regular(directory / _RECEIPT), "rb") as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    raise ValueError("Invalid managed Python receipt")
                identity = json.loads(stream.read(4096))
            if (
                not isinstance(identity, dict) or identity.get("archive_sha256") != release.sha256
                or set(identity) != {"archive_sha256", "executable_sha256"}
            ):
                raise ValueError("Managed Python identity does not match its receipt")
            if verify_executable and (
                is_redirect(executable.parent) or identity["executable_sha256"] != _digest(executable)
            ):
                raise ValueError("Managed Python executable does not match its receipt")
        except (OSError, ValueError) as error:
            raise ValueError(f"Cannot verify managed Python {release.version}: {error}") from error
        return InstalledPython(release, executable)

    def installed(self) -> tuple[InstalledPython, ...]:
        if _host_variant() is None or not self._present():
            return ()
        with project_mutex(self.root):
            return tuple(
                installed for release in self.available() if (installed := self._installed(release))
            )

    def install(self, version: str, *, offline: bool = False) -> InstalledPython:
        variant = _host_variant()
        if variant is None:
            raise ValueError("Managed Python is unavailable for this platform or architecture")
        candidates = self._matching(version)
        if not candidates and not offline:
            discovered = discover_releases(version, variant)
            if discovered:
                self._extend_inventory(discovered)
                candidates = self._matching(version)
        if not candidates:
            message = f"Python {version} is unavailable in the managed Python inventory"
            if offline:
                raise ValueError(f"{message} offline")
            raise ValueError(f"{message}. For older bundles, use ev python refresh --tag YYYYMMDD")
        release = candidates[0]
        if not self._present():
            if offline:
                raise ValueError(f"Managed Python {release.version} is unavailable offline")
            self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        with project_mutex(self.root):
            for candidate in candidates if offline else (release,):
                if existing := self._installed(candidate):
                    return existing
            if offline:
                raise ValueError(f"Managed Python {release.version} is unavailable offline")
            with tempfile.TemporaryDirectory(dir=self.root, prefix=".install-") as temporary:
                stage = Path(temporary)
                archive = stage / "runtime.tar.gz"
                _download(release, archive)
                source = _extract(archive, stage)
                executable = source / release.executable
                digest = _digest(executable)
                try:
                    # A freshly extracted runtime can take longer to start than PATH candidates.
                    runtime = _inspect(executable, timeout=30)
                except (OSError, ValueError, subprocess.SubprocessError) as error:
                    raise ValueError(f"Cannot start verified Python {release.version}: {error}") from error
                if runtime.version != release.version or runtime.identity[4:] != [
                    platform.machine().lower(), 64,
                ]:
                    raise ValueError(f"Archive executable differs from the Python {release.version} inventory")
                replace_project_file(source / _RECEIPT, json.dumps({
                    "archive_sha256": release.sha256,
                    "executable_sha256": digest,
                }, sort_keys=True).encode())
                destination = self.root / release.version
                source.rename(destination)
        return InstalledPython(release, destination / release.executable)

    def _matching(self, version: str) -> tuple[PythonRelease, ...]:
        return tuple(
            release for release in self.available() if version in (release.version, release.series)
        )

    def remove(self, version: str) -> None:
        release = next((release for release in self.available() if release.version == version), None)
        if release is None or not self._present():
            raise ValueError(f"No managed Python installation at exact version {version!r}")
        with project_mutex(self.root):
            if self._installed(release, verify_executable=False) is None:
                raise ValueError(f"No managed Python installation at exact version {version!r}")
            directory = self.root / release.version
            current = Path(getattr(sys, "_base_executable", sys.executable)).resolve()
            if current.is_relative_to(directory.resolve()):
                raise ValueError("Use a different Python interpreter to remove the current installation")
            with tempfile.TemporaryDirectory(dir=self.root, prefix=".remove-") as temporary:
                directory.rename(Path(temporary) / "runtime")
