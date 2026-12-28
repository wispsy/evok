"""Persistent, isolated tool installations and their executable ownership."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import sys
import unicodedata
from contextlib import ExitStack
from dataclasses import asdict, dataclass
from pathlib import Path
from uuid import uuid4

from evok.execution import check_target, run_installed_command
from evok.filesystem import is_redirect, open_regular
from evok.lockfile import LOCK_NAME
from evok.project_env import ProjectEnvironments, environment_lease
from evok.project_files import project_mutex, replace_project_file
from evok.standalone_env import provision_standalone
from evok.tool_wrappers import wrapper_bytes
from evok.tools import tool_distribution, tool_project, tool_requirement, tool_scripts

_ID = re.compile(r"[0-9a-f]{16}")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_INDEX = "https://pypi.org/simple/"
_WINDOWS_EXECUTABLES = {".bat", ".cmd", ".com", ".exe"}


def _command_key(name: str) -> str:
    if os.name == "nt" and Path(name).suffix.lower() in _WINDOWS_EXECUTABLES:
        name = Path(name).stem
    return unicodedata.normalize("NFC", name.casefold())


def _command_name(name: str) -> None:
    check_target(name)
    if name.startswith(".") or any(ord(char) < 32 for char in name):
        raise ValueError(f"Invalid wrapper name: {name!r}")
    if os.name == "nt" and not name.lower().endswith(".exe"):
        raise ValueError(f"Expected a Windows executable: {name!r}")


def _distribution_name(value: str) -> str:
    requirement = tool_requirement(value)
    if requirement.specifier.raw or requirement.extras:
        raise ValueError("Expected an installed tool's distribution name")
    return requirement.name


def _root() -> Path:
    if custom := os.environ.get("EVOK_TOOL_DIR"):
        return Path(custom).expanduser().resolve()
    if os.name == "nt":
        data = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    else:
        data = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    return (data / "evok" / "tools").resolve()


def _bin_directory(root: Path) -> Path:
    if custom := os.environ.get("EVOK_TOOL_BIN_DIR"):
        return Path(custom).expanduser().resolve()
    return root / "bin" if os.name == "nt" else (Path.home() / ".local" / "bin").resolve()


def _read(path: Path, default: dict | None = None) -> dict | None:
    try:
        with os.fdopen(open_regular(path), "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError(f"Expected an ordinary file at {path}")
            data = json.load(stream)
    except FileNotFoundError:
        return default
    if not isinstance(data, dict):
        raise TypeError(f"Invalid managed tool data at {path}")
    return data


def _write(path: Path, data: dict) -> None:
    replace_project_file(path, (json.dumps(data, sort_keys=True) + "\n").encode())


def _owns(path: Path, digest: str) -> bool:
    if is_redirect(path) or not path.is_file():
        return False
    try:
        with os.fdopen(open_regular(path), "rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest() == digest
    except FileNotFoundError:
        return False


def _wrapper_receipts(receipts: dict[str, str]) -> None:
    for name, digest in receipts.items():
        _command_name(name)
        if not _DIGEST.fullmatch(digest):
            raise ValueError(f"Invalid managed wrapper receipt for {name!r}")


@dataclass(frozen=True)
class ToolVersion:
    generation: str
    requirement: str
    index_url: str
    version: str
    interpreter: str
    commands: tuple[str, ...]

    @classmethod
    def read(cls, data: dict) -> ToolVersion:
        version = cls(**(data | {"commands": tuple(data["commands"])}))
        if not _ID.fullmatch(version.generation):
            raise ValueError("Invalid managed tool generation")
        for command in version.commands:
            _command_name(command)
        return version


@dataclass(frozen=True)
class InstalledTool:
    current: ToolVersion
    previous: ToolVersion | None
    wrappers: dict[str, str]

    @classmethod
    def read(cls, data: dict) -> InstalledTool:
        _wrapper_receipts(data["wrappers"])
        current = ToolVersion.read(data["current"])
        if set(current.commands) != data["wrappers"].keys():
            raise ValueError("Managed tool commands differ from their wrapper receipts")
        previous = ToolVersion.read(data["previous"]) if data["previous"] is not None else None
        return cls(current, previous, data["wrappers"])


class ManagedTools:
    """A user-wide store with one atomic commit point for wrapper dispatch."""

    def __init__(self, root: Path | None = None):
        self.root = _root() if root is None else root
        self.generations = self.root / "g"
        self.registry = self.root / "installed.json"
        self.pending = self.root / "pending.json"

    def _state(self) -> tuple[str | None, Path, dict[str, InstalledTool]]:
        state = _read(self.registry)
        if state is None:
            return None, _bin_directory(self.root), {}
        try:
            revision = state["revision"]
            bin_dir = Path(state["bin"])
            if not _ID.fullmatch(revision) or not bin_dir.is_absolute():
                raise ValueError("Invalid managed tool revision or executable directory")
            tools = {name: InstalledTool.read(tool) for name, tool in state["tools"].items()}
        except (AttributeError, KeyError, TypeError) as error:
            raise ValueError(f"Invalid managed tool data at {self.registry}") from error
        return revision, bin_dir, tools

    def _recover(self, revision: str | None) -> None:
        pending = _read(self.pending)
        if pending is None:
            return
        try:
            before, after = pending["before"], pending["after"]
            bin_dir = Path(pending["bin"])
            added, removed = pending["added"], pending["removed"]
            if revision not in {before, after} or not _ID.fullmatch(after) or not bin_dir.is_absolute():
                raise ValueError("Invalid interrupted managed tool transaction")
            _wrapper_receipts(added)
            _wrapper_receipts(removed)
        except (AttributeError, KeyError, TypeError) as error:
            raise ValueError(f"Invalid managed tool data at {self.pending}") from error
        if is_redirect(bin_dir):
            raise ValueError(f"Expected an ordinary executable directory at {bin_dir}")
        stage = bin_dir / f".evok-{after}"
        if is_redirect(stage):
            raise ValueError(f"Expected an ordinary wrapper staging directory at {stage}")
        if revision == after:
            for name, digest in removed.items():
                path = bin_dir / name
                if _owns(path, digest):
                    path.unlink(missing_ok=True)
        elif stage.is_dir():
            for name, digest in added.items():
                path, staged = bin_dir / name, stage / name
                if staged.is_file() and _owns(path, digest) and path.samefile(staged):
                    path.unlink(missing_ok=True)
        if stage.is_dir():
            for name in added:
                (stage / name).unlink(missing_ok=True)
            stage.rmdir()
        self.pending.unlink()

    def _collect(self, tools: dict[str, InstalledTool]) -> None:
        keep = {
            version.generation for tool in tools.values() for version in (tool.current, tool.previous)
            if version is not None
        }
        for path in self.generations.iterdir():
            if not _ID.fullmatch(path.name) or path.name in keep or is_redirect(path):
                continue
            if not path.is_dir():
                continue
            try:
                with environment_lease(path, exclusive=True, wait=False):
                    shutil.rmtree(path)
                if os.name == "nt":
                    path.with_suffix(".lease").unlink(missing_ok=True)
            except BlockingIOError:
                continue

    def _prepare(self, *, changing: bool = False) -> tuple[str | None, Path, dict[str, InstalledTool]]:
        revision, bin_dir, tools = self._state()
        self._recover(revision)
        if changing and os.environ.get("EVOK_TOOL_BIN_DIR") and bin_dir != _bin_directory(self.root):
            raise ValueError(f"This tool store already uses the executable directory {bin_dir}")
        if is_redirect(self.generations):
            raise ValueError(f"Expected an ordinary tool generations directory at {self.generations}")
        self.generations.mkdir(exist_ok=True, mode=0o700)
        self._collect(tools)
        return revision, bin_dir, tools

    def list(self) -> tuple[Path, dict[str, InstalledTool]]:
        if not self.root.exists():
            return _bin_directory(self.root), {}
        with project_mutex(self.root):
            _, bin_dir, tools = self._prepare()
            return bin_dir, tools

    def install(self, distribution: str, *, index_url: str | None = None) -> ToolVersion:
        requirement = tool_requirement(distribution)
        return self._change(requirement.name, "install", distribution=distribution, index=index_url)

    def upgrade(self, distribution: str, *, index_url: str | None = None) -> ToolVersion:
        return self._change(_distribution_name(distribution), "upgrade", index=index_url)

    def rollback(self, distribution: str) -> ToolVersion:
        return self._change(_distribution_name(distribution), "rollback")

    def remove(self, distribution: str) -> ToolVersion:
        return self._change(_distribution_name(distribution), "remove")

    def _build(self, name: str, distribution: str, index: str) -> ToolVersion:
        generation = uuid4().hex[:16]
        root = self.generations / generation
        requirement = tool_requirement(distribution)
        project = "evok-managed-tool" if name != "evok-managed-tool" else "evok-managed-install"
        with provision_standalone(root, tool_project(requirement, name=project), index=index) as (
            _, environment,
        ):
            package = tool_distribution(environment, name)
            commands = sorted(
                file.name for file in tool_scripts(environment, package)
                if file.is_file() and os.access(file, os.X_OK)
                and (os.name != "nt" or file.suffix.lower() == ".exe")
            )
            if not commands:
                raise ValueError(f"Distribution {name!r} provides no executable commands")
            for command in commands:
                _command_name(command)
            if len(set(map(_command_key, commands))) != len(commands):
                raise ValueError(f"Distribution {name!r} contains colliding executable names")
            return ToolVersion(
                generation, distribution, index, package.version, sys.executable, tuple(commands),
            )

    def _change(
        self, name: str, action: str, *, distribution: str = "", index: str | None = None,
    ) -> ToolVersion:
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        with project_mutex(self.root):
            revision, bin_dir, tools = self._prepare(changing=True)
            old = tools.get(name)
            if action == "install":
                if old is not None:
                    raise ValueError(f"Tool {name!r} is already installed. Use ev tool upgrade.")
                current = self._build(name, distribution, index or _INDEX)
                previous = None
            elif old is None:
                raise ValueError(f"Tool {name!r} is not installed")
            elif action == "remove":
                current, previous = None, None
            elif action == "rollback":
                current, previous = old.previous, old.current
                if current is None:
                    raise ValueError(f"No previous installation is available for {name!r}")
                if not self._environment(current, verify=True):
                    raise ValueError(f"The previous installation of {name!r} is unavailable or damaged")
            else:
                previous = old.current
                current = self._build(name, previous.requirement, index or previous.index_url)
                if current.interpreter == previous.interpreter and self._environment(previous, verify=True):
                    before = self.generations / previous.generation / LOCK_NAME
                    after = self.generations / current.generation / LOCK_NAME
                    if before.is_file() and before.read_bytes() == after.read_bytes():
                        current, previous = previous, old.previous
            self._commit(revision, bin_dir, tools, name, current, previous)
            return current if current is not None else old.current

    def _environment(self, version: ToolVersion, *, verify: bool = False) -> Path | None:
        root = self.generations / version.generation
        if is_redirect(self.generations) or is_redirect(root):
            raise ValueError(f"Expected an ordinary tool generation at {root}")
        store = ProjectEnvironments(root)
        environment = store.active()
        if verify and environment is not None and not store._can_activate(environment):
            return None
        return environment

    def _commit(
        self, revision: str | None, bin_dir: Path, tools: dict[str, InstalledTool], name: str,
        current: ToolVersion | None, previous: ToolVersion | None,
    ) -> None:
        old = tools.get(name)
        wrappers = old.wrappers if old is not None else {}
        desired = current.commands if current is not None else ()
        receipts = {}
        added = {}
        removed = {command: digest for command, digest in wrappers.items() if command not in desired}
        if desired:
            bin_dir.mkdir(parents=True, exist_ok=True)
            if is_redirect(bin_dir):
                raise ValueError(f"Expected an ordinary executable directory at {bin_dir}")
            occupied: dict[str, set[str]] = {}
            for path in bin_dir.iterdir():
                occupied.setdefault(_command_key(path.name), set()).add(path.name)
            reserved = {
                _command_key(command) for other, tool in tools.items() if other != name
                for command in tool.wrappers
            }
            for command in desired:
                path = bin_dir / command
                key = _command_key(command)
                entries = occupied.get(key, set())
                if key in reserved:
                    raise ValueError(f"Executable {command!r} is already owned by another tool")
                if entries:
                    digest = wrappers.get(command)
                    if entries != {command} or digest is None or not _owns(path, digest):
                        raise ValueError(f"Executable {command!r} collides with a file in {bin_dir}")
                    receipts[command] = digest
                else:
                    added[command] = wrapper_bytes(self.root, name, command)
                    receipts[command] = hashlib.sha256(added[command]).hexdigest()
            tools[name] = InstalledTool(current, previous, receipts)
        else:
            del tools[name]

        if is_redirect(bin_dir):
            raise ValueError(f"Expected an ordinary executable directory at {bin_dir}")
        next_revision = uuid4().hex[:16]
        _write(self.pending, {
            "before": revision, "after": next_revision, "bin": str(bin_dir),
            "added": {command: receipts[command] for command in added}, "removed": removed,
        })
        try:
            if added:
                stage = bin_dir / f".evok-{next_revision}"
                stage.mkdir(mode=0o700)
                for command, contents in added.items():
                    staged = stage / command
                    staged.write_bytes(contents)
                    if os.name != "nt":
                        staged.chmod(0o755)
                    try:
                        os.link(staged, bin_dir / command)
                    except FileExistsError as error:
                        raise ValueError(f"Executable {command!r} collides with a file in {bin_dir}") from error
            _write(self.registry, {
                "revision": next_revision, "bin": str(bin_dir),
                "tools": {tool_name: asdict(tool) for tool_name, tool in tools.items()},
            })
        except Exception:
            self._recover(self._state()[0])
            raise
        self._recover(next_revision)
        self._collect(tools)


def launch(root: str, distribution: str, command: str, args: list[str]) -> int:
    """Dispatch a wrapper with a lease on the selected installation."""
    try:
        store = ManagedTools(Path(root))
        with ExitStack() as leases:
            with project_mutex(store.root):
                _, _, tools = store._state()
                tool = tools.get(distribution)
                if tool is None or command not in tool.wrappers:
                    raise ValueError(f"Command {command!r} is no longer installed for {distribution!r}")
                current = tool.current
                environment = store._environment(current)
                if environment is None:
                    raise ValueError(f"The installation of {distribution!r} is unavailable")
                leases.enter_context(environment_lease(store.generations / current.generation))
            result = run_installed_command(environment, command, args)
    except (OSError, TypeError, ValueError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    return result.returncode if result.returncode >= 0 else 128 - result.returncode
