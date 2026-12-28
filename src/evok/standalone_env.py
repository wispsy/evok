"""Lease a reusable environment backed by a standalone project declaration."""

from __future__ import annotations

import hashlib
import json
import sys
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import asdict
from pathlib import Path

from evok.cache import default_cache_dir
from evok.install import InstallPlan
from evok.lockfile import LOCK_NAME, Lockfile, locked_environment, plan_lock
from evok.project_files import project_mutex, replace_project_file
from evok.targets import ResolutionTarget


@contextmanager
def provision_standalone(
    root: Path, config: str, *, index: str, lock: Lockfile | None = None,
) -> Iterator[tuple[InstallPlan, Path]]:
    """Prepare a standalone project at its permanent path and lease its environment."""
    pyproject = root / "pyproject.toml"
    data = config.encode()
    root.mkdir(exist_ok=True, mode=0o700)
    if not pyproject.is_file():
        replace_project_file(pyproject, data)
    elif pyproject.read_bytes() != data:
        raise ValueError(f"Standalone project configuration differs at {pyproject}")
    if lock is None and not (root / LOCK_NAME).is_file():
        lock = plan_lock(root, index_url=index)
    with locked_environment(root, update=lock) as environment:
        yield environment


@contextmanager
def standalone_environment(
    config: str, *, index: str, target: ResolutionTarget,
    cache_name: str, identity_label: str, lock: Lockfile | None = None,
) -> Iterator[tuple[InstallPlan, Path]]:
    """Resolve or replay a lock and hold a lease for the caller's execution."""
    inputs = (config, index, asdict(target), sys.executable)
    if lock is not None:
        inputs += (lock.to_json(),)
    identity = hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()
    # Leave room for venv and wheel paths on Windows. Validate the complete
    # identity in the manifest before using the abbreviated directory name.
    cache = default_cache_dir() / cache_name
    root = cache / identity[:24]
    coordination = cache / ".locks" / root.name
    coordination.mkdir(parents=True, exist_ok=True, mode=0o700)
    with ExitStack() as stack:
        with project_mutex(coordination):
            declaration = f"# {identity_label}: {identity}\n{config}"
            environment = stack.enter_context(
                provision_standalone(root, declaration, index=index, lock=lock)
            )
        yield environment
