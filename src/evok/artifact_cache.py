"""Content-addressed storage for verified wheel archives."""

from __future__ import annotations

import hashlib
import os
import re
import stat
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from evok.cache import default_cache_dir
from evok.filesystem import is_redirect, open_regular
from evok.project_files import project_mutex

_DIGEST = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True)
class CachedArtifact:
    sha256: str
    size: int
    last_used: float


class ArtifactCache:
    """Share wheel bytes by SHA256 without sharing installed environment files."""

    def __init__(self, root: Path | str | None = None):
        cache = Path(root).expanduser().resolve() if root is not None else default_cache_dir()
        self.directory = cache / "artifacts" / "sha256"

    def _check_location(self) -> None:
        if is_redirect(self.directory) or is_redirect(self.directory.parent):
            raise OSError("Wheel artifact cache directory cannot be a symbolic link")

    def fetch(self, digest: str, *, limit: int, label: str, download: Callable[[], bytes]) -> bytes:
        """Reuse verified bytes or fetch and atomically cache a verified download."""
        if not _DIGEST.fullmatch(digest):
            raise ValueError("Wheel artifact cache requires a SHA256 digest")
        path = self.directory / (digest + ".whl")
        try:
            self._check_location()
            if self.directory.is_dir():
                with project_mutex(self.directory):
                    cached = self._read(path, digest, limit)
                    if cached is not None:
                        return cached
        except OSError:
            # A read-only or unavailable cache does not prevent installation.
            pass

        content = download()
        if len(content) > limit or hashlib.sha256(content).hexdigest() != digest:
            raise ValueError(f"SHA256 mismatch or size limit exceeded for {label}")
        try:
            self._check_location()
            self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            with project_mutex(self.directory):
                self._store(path, content)
        except OSError:
            pass
        return content

    def _read(self, path: Path, digest: str, limit: int) -> bytes | None:
        try:
            handle = open_regular(path)
        except OSError:
            return None
        with os.fdopen(handle, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
                return None
            content = stream.read(limit + 1)
            if len(content) > limit or hashlib.sha256(content).hexdigest() != digest:
                return None
        try:
            os.utime(path, None, follow_symlinks=False)
        except (OSError, NotImplementedError):
            pass
        return content

    def _store(self, path: Path, content: bytes) -> None:
        if is_redirect(path):
            return
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(
                dir=self.directory, prefix=".wheel-", delete=False
            ) as stream:
                temporary = Path(stream.name)
                stream.write(content)
            temporary.replace(path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def _entries(self) -> list[CachedArtifact]:
        results = []
        for path in self.directory.glob("*.whl"):
            if not _DIGEST.fullmatch(path.stem):
                continue
            entry = path.lstat()
            if stat.S_ISREG(entry.st_mode) and not is_redirect(path):
                results.append(CachedArtifact(path.stem, entry.st_size, entry.st_mtime))
        return sorted(results, key=lambda artifact: artifact.sha256)

    def entries(self) -> list[CachedArtifact]:
        self._check_location()
        if not self.directory.is_dir():
            return []
        with project_mutex(self.directory):
            return self._entries()

    def collect(self, *, older_than_days: int = 30, apply: bool = False) -> list[CachedArtifact]:
        """Preview or remove archive bytes unused since the cutoff."""
        if older_than_days < 0:
            raise ValueError("Minimum artifact age must be nonnegative")
        self._check_location()
        if not self.directory.is_dir():
            return []
        cutoff = time.time() - older_than_days * 86400
        with project_mutex(self.directory):
            entries = [artifact for artifact in self._entries() if artifact.last_used <= cutoff]
            if apply:
                for artifact in entries:
                    (self.directory / (artifact.sha256 + ".whl")).unlink(missing_ok=True)
        return entries
