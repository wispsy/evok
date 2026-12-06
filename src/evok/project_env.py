"""Manage completed project environments and cooperating process leases."""

from __future__ import annotations

import fcntl
import json
import math
import os
import re
import shutil
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from evok.environment_integrity import verify
from evok.project_files import project_mutex, replace_project_file

_ENV_NAME = re.compile(r"env-[a-z0-9_]{8}")
_IDENTITY = re.compile(r"[0-9a-f]{64}")
_RECEIPT = ".evok-environment.json"
_PREVIOUS = ".evok-previous"


@contextmanager
def environment_lease(path: Path, *, exclusive: bool = False, wait: bool = True):
    """Keep an environment available while a cooperating process uses it."""
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        flags = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        fcntl.flock(descriptor, flags if wait else flags | fcntl.LOCK_NB)
        yield
    finally:
        os.close(descriptor)


@dataclass(frozen=True)
class InstalledEnvironment:
    path: Path
    identity: str | None
    created_at: float
    integrity: dict | None = None

    @property
    def name(self) -> str:
        return self.path.name


class ProjectEnvironments:
    """The environments that a project's Evok installation can activate."""

    def __init__(self, root: Path | str):
        self.root = Path(root).resolve()
        self.state = self.root / ".evok"
        self.link = self.state / "venv"
        if self.state.is_symlink():
            raise ValueError(f"Expected a project directory at {self.state}")

    def active(self) -> Path | None:
        if not self.link.is_symlink():
            if self.link.exists():
                raise ValueError(f"An unmanaged environment already exists at {self.link}")
            return None
        target = os.readlink(self.link)
        if not _ENV_NAME.fullmatch(target):
            raise ValueError(f"An unmanaged environment link exists at {self.link}")
        path = self.state / target
        if path.is_symlink():
            raise ValueError(f"An unmanaged environment link exists at {path}")
        return path if path.is_dir() else None

    def _read(self, path: Path) -> InstalledEnvironment | None:
        if (
            not _ENV_NAME.fullmatch(path.name)
            or path.is_symlink()
            or not (path / "pyvenv.cfg").is_file()
            or not (path / "bin" / "python").is_file()
        ):
            return None
        receipt = path / _RECEIPT
        if receipt.is_symlink():
            return None
        if not receipt.is_file():
            # Evok 0.2 installations used this directory layout without receipts.
            return InstalledEnvironment(path, None, path.stat().st_mtime)
        try:
            data = json.loads(receipt.read_bytes())
            identity, created = data["identity"], data["created"]
            if (
                _IDENTITY.fullmatch(identity)
                and isinstance(created, (int, float))
                and math.isfinite(created)
            ):
                return InstalledEnvironment(path, identity, created, data.get("integrity"))
        except (KeyError, TypeError, ValueError):
            pass
        return None

    def installed(self) -> list[InstalledEnvironment]:
        if not self.state.is_dir():
            return []
        environments = [env for path in self.state.iterdir() if (env := self._read(path))]
        return sorted(environments, key=lambda env: (-env.created_at, env.name))

    def previous(self, path: Path | None) -> Path | None:
        if path is None:
            return None
        record = path / _PREVIOUS
        if not record.is_file() or record.is_symlink():
            return None
        name = record.read_text(encoding="utf-8").strip()
        if not _ENV_NAME.fullmatch(name):
            return None
        previous = self.state / name
        return previous if self._read(previous) is not None else None

    def _activate(self, path: Path) -> Path:
        active = self.active()
        if path == active:
            return path
        previous = active
        if active is not None and not self._can_activate(active):
            previous = self.previous(active)
            if previous is not None and not self._can_activate(previous):
                previous = None
        replace_project_file(path / _PREVIOUS, (previous.name if previous else "").encode())
        return self._switch(path)

    def _switch(self, path: Path) -> Path:
        # Relative to the link's final location so console scripts keep the actual venv path.
        activation = path / ".activate-venv"
        activation.unlink(missing_ok=True)
        activation.symlink_to(path.name, target_is_directory=True)
        activation.replace(self.link)
        return path

    def _complete(self, path: Path, identity: str, integrity: dict) -> None:
        receipt = {"identity": identity, "created": time.time(), "integrity": integrity}
        replace_project_file(path / _RECEIPT, json.dumps(receipt).encode())

    def _can_activate(self, path: Path) -> bool:
        environment = self._read(path)
        return environment is not None and (
            environment.integrity is None or verify(path, environment.integrity)
        )

    def activate(self, name: str) -> Path:
        with project_mutex(self.root):
            if not _ENV_NAME.fullmatch(name) or self._read(self.state / name) is None:
                raise ValueError(f"Unknown Evok environment: {name}")
            if not self._can_activate(self.state / name):
                raise ValueError(f"Evok environment has damaged files: {name}")
            return self._activate(self.state / name)

    def rollback(self) -> Path:
        with project_mutex(self.root):
            previous = self.previous(self.active())
            if previous is None or not self._can_activate(previous):
                raise ValueError("No previous Evok environment is available")
            return self._activate(previous)

    def collect(self, *, older_than_days: int = 7, apply: bool = False) -> list[Path]:
        """Find or remove old inactive environments while honoring active leases."""
        if older_than_days < 0:
            raise ValueError("Minimum environment age must be nonnegative")
        cutoff = time.time() - older_than_days * 86400
        collected = []
        with project_mutex(self.root):
            active = self.active()
            protected = {active, self.previous(active)}
            if shell := os.environ.get("VIRTUAL_ENV"):
                protected.add(Path(shell).resolve())
            for environment in self.installed():
                path = environment.path
                if path in protected or environment.created_at > cutoff:
                    continue
                try:
                    with environment_lease(path, exclusive=True, wait=False):
                        if apply:
                            shutil.rmtree(path)
                        collected.append(path)
                except BlockingIOError:
                    continue
        return collected
