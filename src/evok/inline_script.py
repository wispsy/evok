"""Read PEP 723 metadata and lease a cached standalone script environment."""

from __future__ import annotations

import hashlib
import json
import re
import sys
import tokenize
import tomllib
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path

from evok.cache import default_cache_dir
from evok.install import InstallPlan
from evok.lockfile import LOCK_NAME, locked_environment, plan_lock
from evok.project_files import project_mutex, replace_project_file
from evok.resolver import Requirement
from evok.targets import ResolutionTarget, TargetContext

_HEADER = r"# /// (?P<kind>[A-Za-z0-9-]+)"
_BLOCK = re.compile(rf"^{_HEADER}\n(?P<body>(?:#(?: [^\n]*)?\n)*)# ///$", re.MULTILINE)
_DEFAULT_INDEX = "https://pypi.org/simple/"


@dataclass(frozen=True)
class ScriptMetadata:
    dependencies: tuple[str, ...]
    requires_python: str | None


def read_script_metadata(path: Path) -> ScriptMetadata | None:
    """Read a script block using Python's source encoding rules."""
    try:
        with tokenize.open(path) as stream:
            text = stream.read()
    except (SyntaxError, UnicodeError):
        # The execution path also accepts zipapps and lets Python diagnose its source.
        return None

    seen = set()
    metadata = None
    for match in _BLOCK.finditer(text):
        kind = match["kind"]
        if kind in seen:
            raise ValueError(f"Multiple inline {kind!r} blocks in {path}")
        seen.add(kind)
        if kind != "script":
            continue
        body = match["body"].splitlines(keepends=True)
        if any(re.fullmatch(_HEADER, line.rstrip("\n")) for line in body):
            raise ValueError(f"Nested inline metadata block in {path}")
        metadata = tomllib.loads(
            "".join(line[2:] if line.startswith("# ") else line[1:] for line in body)
        )
    if metadata is None:
        return None

    dependencies = metadata.get("dependencies", [])
    if not isinstance(dependencies, list) or not all(isinstance(dep, str) for dep in dependencies):
        raise ValueError("Inline script dependencies must be an array of strings")
    for dependency in dependencies:
        Requirement.parse(dependency)
    requires_python = metadata.get("requires-python")
    if requires_python is not None and (
        not isinstance(requires_python, str) or not requires_python.strip()
    ):
        raise ValueError("Inline script requires-python must be a version specifier")
    if not isinstance(metadata.get("tool", {}), dict):
        raise TypeError("Inline script tool configuration must be a table")
    return ScriptMetadata(tuple(dependencies), requires_python)


@contextmanager
def script_environment(
    metadata: ScriptMetadata, *, index_url: str | None = None
) -> Iterator[tuple[InstallPlan, Path]]:
    """Resolve once per dependency declaration, index and interpreter."""
    target = ResolutionTarget.current()
    if metadata.requires_python and not TargetContext(target).allows_python(metadata.requires_python):
        raise ValueError(
            f"Script requires Python {metadata.requires_python}; running Python {target.python}"
        )
    index = _DEFAULT_INDEX if index_url is None else index_url
    dependencies = json.dumps(metadata.dependencies, ensure_ascii=False)
    config = f'[project]\nname = "evok-inline-script"\ndependencies = {dependencies}\n'
    if metadata.requires_python:
        config += f"requires-python = {json.dumps(metadata.requires_python)}\n"
    identity = hashlib.sha256(
        json.dumps((config, index, asdict(target), sys.executable), sort_keys=True).encode()
    ).hexdigest()
    # Leave room for venv and wheel paths on Windows. Validate the complete
    # identity in the manifest before using the abbreviated directory name.
    cache = default_cache_dir() / "scripts"
    root = cache / identity[:24]
    coordination = cache / ".locks" / root.name
    coordination.mkdir(parents=True, exist_ok=True, mode=0o700)
    pyproject = root / "pyproject.toml"
    data = f"# Inline script cache identity: {identity}\n{config}".encode()
    with ExitStack() as stack:
        with project_mutex(coordination):
            root.mkdir(exist_ok=True, mode=0o700)
            if not pyproject.is_file():
                replace_project_file(pyproject, data)
            elif pyproject.read_bytes() != data:
                raise ValueError(f"Cached inline script configuration differs at {pyproject}")
            lock = None if (root / LOCK_NAME).is_file() else plan_lock(root, index_url=index)
            environment = stack.enter_context(locked_environment(root, update=lock))
        yield environment
