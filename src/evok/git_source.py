"""Stage the archive of one explicitly selected Git commit."""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit


@dataclass(frozen=True)
class GitReference:
    url: str
    commit: str

    @classmethod
    def parse(cls, reference: str) -> GitReference:
        url, separator, commit = reference.removeprefix("git+").rpartition("@")
        if not reference.startswith("git+") or not separator or not re.fullmatch(
            r"[0-9a-f]{40}", commit
        ):
            raise ValueError("Git sources require a full 40-character lowercase commit ID")
        parts = urlsplit(url)
        if (
            any(ord(char) <= 32 or ord(char) == 127 for char in url)
            or "\\" in url or "?" in url or "#" in url or parts.username is not None
            or (parts.scheme == "https" and not parts.hostname)
            or (parts.scheme == "file" and (
                not url.startswith("file:///") or parts.netloc or parts.path.startswith("//")
            ))
            or parts.scheme not in ("https", "file")
        ):
            raise ValueError("Git sources require a credential-free HTTPS or local file URL")
        return cls(url, commit)


@dataclass(frozen=True)
class GitBuildSource:
    url: str
    commit: str
    sha256: str

    @property
    def reference(self) -> GitReference:
        return GitReference(self.url, self.commit)


def archive_commit(reference: GitReference, state: Path, *, limit: int) -> bytes:
    """Fetch into an isolated repository without checking out or running the source."""
    repository = state / "git"
    repository.mkdir()
    protocol = urlsplit(reference.url).scheme
    environment = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    environment.update({
        "GIT_ALLOW_PROTOCOL": protocol,
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
    })

    def git(action: str, *arguments: str) -> bytes:
        try:
            return subprocess.run(
                ["git", "-c", "core.hooksPath=", action, *arguments],
                cwd=repository, env=environment, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=90, check=True,
            ).stdout
        except FileNotFoundError as error:
            raise ValueError("Git is required to lock Git source dependencies") from error
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
            raise ValueError(f"Cannot {action} Git source at commit {reference.commit}") from error

    git("init", "--bare", "--template=")
    git("fetch", "--depth=1", "--no-tags", "--no-recurse-submodules", "--", reference.url, reference.commit)
    if git("rev-parse", "--verify", "FETCH_HEAD^{commit}").strip() != reference.commit.encode("ascii"):
        raise ValueError("Git source did not resolve to the requested commit")
    entries = git("ls-tree", "-rz", reference.commit).split(b"\x00")[:-1]
    if any(item.split(b" ", 1)[0] not in (b"100644", b"100755") for item in entries):
        raise ValueError("Git source contains a submodule, symlink, or unsupported entry")
    archive = state / "source.tar.gz"
    git("archive", "--format=tar.gz", "--prefix=source/", f"--output={archive}", reference.commit)
    with archive.open("rb") as stream:
        content = stream.read(limit + 1)
    if len(content) > limit:
        raise ValueError("Git source archive exceeds the supported size")
    return content
