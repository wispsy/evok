"""Read PEP 723 metadata and lease a cached standalone script environment."""

from __future__ import annotations

import difflib
import hashlib
import io
import json
import re
import sys
import tempfile
import tokenize
import tomllib
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path

from evok.cache import default_cache_dir
from evok.filesystem import is_redirect
from evok.install import InstallPlan
from evok.lockfile import LOCK_NAME, Lockfile, locked_environment, plan_lock
from evok.project_edit import DependencyEdit, edit_dependency_array
from evok.project_files import project_mutex, replace_project_file
from evok.resolver import Requirement
from evok.targets import LockedTarget, ResolutionTarget, TargetContext

_HEADER = r"# /// (?P<kind>[A-Za-z0-9-]+)"
_BLOCK = re.compile(rf"^{_HEADER}\n(?P<body>(?:#(?: [^\n]*)?\n)*)# ///$", re.MULTILINE)
_SCRIPT_START = re.compile(r"^# /// script(?:[ \t].*)?$", re.MULTILINE)
_LINE_END = re.compile(r"\r\n|\r|\n")
_DEFAULT_INDEX = "https://pypi.org/simple/"


@dataclass(frozen=True)
class ScriptMetadata:
    dependencies: tuple[str, ...]
    requires_python: str | None

    def project_config(self) -> str:
        dependencies = json.dumps(self.dependencies, ensure_ascii=False)
        config = f'[project]\nname = "evok-inline-script"\ndependencies = {dependencies}\n'
        if self.requires_python:
            config += f"requires-python = {json.dumps(self.requires_python)}\n"
        return config


def read_script_metadata(path: Path) -> ScriptMetadata | None:
    """Read a script block using Python's source encoding rules."""
    try:
        with tokenize.open(path) as stream:
            text = stream.read()
    except (SyntaxError, UnicodeError):
        # The execution path also accepts zipapps and lets Python diagnose its source.
        return None

    return _script_metadata(text, path)


def _script_metadata(text: str, path: Path, *, editing: bool = False) -> ScriptMetadata | None:
    seen = set()
    metadata = None
    for match in _BLOCK.finditer(text):
        kind = match["kind"]
        if kind in seen:
            raise ValueError(f"Multiple inline {kind!r} blocks in {path}")
        seen.add(kind)
        if kind != "script":
            continue
        body = [line + "\n" for line in match["body"].split("\n")[:-1]]
        if any(re.fullmatch(_HEADER, line.rstrip("\n")) for line in body):
            raise ValueError(f"Nested inline metadata block in {path}")
        metadata = tomllib.loads(
            "".join(line[2:] if line.startswith("# ") else line[1:] for line in body)
        )
    if editing and len(_SCRIPT_START.findall(text)) != (metadata is not None):
        raise ValueError(f"Malformed inline script metadata in {path}")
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


def plan_script_dependency_edit(
    path: Path, *, add: tuple[str, ...] = (), remove: tuple[str, ...] = (),
) -> DependencyEdit:
    """Edit PEP 723 TOML while retaining the script's encoding and original source."""
    path = path.absolute()
    if is_redirect(path) or not path.is_file():
        raise ValueError(f"Expected a regular script at {path}")
    raw = path.read_bytes()
    encoding, _ = tokenize.detect_encoding(io.BytesIO(raw).readline)
    before = raw.decode(encoding)
    text = _LINE_END.sub("\n", before)
    if _script_metadata(text, path, editing=True) is None:
        raise ValueError(f"No inline script metadata in {path}")
    match = next(block for block in _BLOCK.finditer(text) if block["kind"] == "script")
    start, end = match.span("body")
    # Offsets into the normalized text identify whole lines in the original source.
    line_ends = [0, *(newline.end() for newline in _LINE_END.finditer(before))]
    first, last = (text.count("\n", 0, offset) for offset in (start, end))
    original = [before[line_ends[line]:line_ends[line + 1]] for line in range(first, last)]
    body = [line + "\n" for line in match["body"].split("\n")[:-1]]
    lines = [line[2:] if line.startswith("# ") else line[1:] for line in body]
    edited = edit_dependency_array("".join(lines), add=add, remove=remove, inline=True)
    newline = _LINE_END.search(before[line_ends[first - 1]:line_ends[first]])[0]
    result = [line + "\n" for line in edited.split("\n")[:-1]]
    rewritten = []
    for tag, old_start, old_end, new_start, new_end in difflib.SequenceMatcher(
        a=lines, b=result, autojunk=False
    ).get_opcodes():
        if tag == "equal":
            rewritten.extend(original[old_start:old_end])
        else:
            rewritten.extend(
                "# " + line.removesuffix("\n") + newline for line in result[new_start:new_end]
            )
    after = before[:line_ends[first]] + "".join(rewritten) + before[line_ends[last]:]
    _script_metadata(_LINE_END.sub("\n", after), path, editing=True)
    return DependencyEdit(path, before, after, encoding)


def script_lock_path(script: Path) -> Path:
    return script.with_name(script.name + ".lock")


def plan_script_lock(script: Path, *, index_url: str) -> Lockfile:
    """Resolve the dependencies declared by a PEP 723 script."""
    metadata = read_script_metadata(script)
    if metadata is None:
        raise ValueError(f"No inline script metadata in {script}")
    with tempfile.TemporaryDirectory(prefix="ev-script-lock-") as directory:
        root = Path(directory)
        (root / "pyproject.toml").write_text(metadata.project_config(), encoding="utf-8")
        lock = plan_lock(root, index_url=index_url)
    if read_script_metadata(script) != metadata:
        raise ValueError(f"Inline script metadata changed while locking {script}")
    return lock


def _read_script_lock(script: Path, metadata: ScriptMetadata) -> Lockfile | None:
    path = script_lock_path(script)
    if is_redirect(path):
        raise ValueError(f"Expected a regular script lock at {path}")
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    lock = Lockfile.from_json(text)
    if not isinstance(lock.target, LockedTarget) or lock.groups or lock.editables:
        raise ValueError(f"Invalid standalone script lock at {path}")
    if lock.dependencies != metadata.dependencies or lock.requires_python != metadata.requires_python:
        raise ValueError(f"Script lock is stale at {path}. Run ev lock --script {script}")
    try:
        lock.target.check_host()
    except ValueError as error:
        raise ValueError(f"Script lock targets a different interpreter or platform at {path}") from error
    return lock


@contextmanager
def script_environment(
    script: Path, metadata: ScriptMetadata, *, index_url: str | None = None
) -> Iterator[tuple[InstallPlan, Path]]:
    """Replay the adjacent lock or resolve once per declaration and interpreter."""
    target = ResolutionTarget.current()
    if metadata.requires_python and not TargetContext(target).allows_python(metadata.requires_python):
        raise ValueError(
            f"Script requires Python {metadata.requires_python}; running Python {target.python}"
        )
    lock = _read_script_lock(script, metadata)
    if lock is not None:
        if index_url is not None and index_url.rstrip("/") != lock.index_url.rstrip("/"):
            raise ValueError("--index-url differs from the script lock's index")
        index = lock.index_url
    else:
        index = _DEFAULT_INDEX if index_url is None else index_url
    config = metadata.project_config()
    inputs = (config, index, asdict(target), sys.executable)
    if lock is not None:
        inputs += (lock.to_json(),)
    identity = hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()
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
            if lock is None and not (root / LOCK_NAME).is_file():
                lock = plan_lock(root, index_url=index)
            environment = stack.enter_context(locked_environment(root, update=lock))
        yield environment
