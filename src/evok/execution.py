"""Execute project tools in the environment recorded by an Evok lock."""

from __future__ import annotations

import os
import subprocess
from collections.abc import Sequence
from pathlib import Path

from evok.filesystem import validate_windows_component
from evok.lockfile import locked_environment
from evok.project import find_project
from evok.venv_paths import python_path, scripts_path
from evok.workspace import Workspace


def run_project_command(
    target: str,
    args: Sequence[str] = (),
    *,
    project: Path | str | None = None,
    module: bool = False,
    lock_target: str | None = None,
) -> subprocess.CompletedProcess:
    """Run an installed tool or a Python module and return its process result."""
    check_target(target, module=module)
    directory = Path.cwd() if project is None else Path(project).expanduser().resolve()
    workspace = Workspace.discover(directory)
    selected = workspace.root_project if workspace is not None else find_project(directory)
    if selected is None:
        raise ValueError(f"No Evok project found for {directory}")

    with locked_environment(selected.root, lock_target=lock_target) as (_, environment):
        return run_installed_command(environment, target, args, module=module)


def check_target(target: str, *, module: bool = False) -> None:
    if not target or target in {".", ".."} or any(char in target for char in "/\\\0"):
        raise ValueError("Expected an installed command name or a Python module name")
    if module and not all(part.isidentifier() for part in target.split(".")):
        raise ValueError(f"Invalid Python module name: {target!r}")
    if os.name == "nt" and not module:
        validate_windows_component(target)


def installed_script(environment: Path, target: str) -> Path:
    if os.name == "nt" and not target.lower().endswith(".exe"):
        target += ".exe"
    return scripts_path(environment) / target


def run_installed_command(
    environment: Path, target: str, args: Sequence[str], *, module: bool = False,
) -> subprocess.CompletedProcess:
    """Launch a validated command from a leased environment."""
    scripts = scripts_path(environment)
    executable = python_path(environment) if module else installed_script(environment, target)
    if not module and not (executable.is_file() and os.access(executable, os.X_OK)):
        raise ValueError(f"Command {executable.name!r} is unavailable in the locked environment")
    command = [str(executable)]
    if module:
        command.extend(("-E", "-m", target))
    variables = dict(os.environ)
    for name in ("PYTHONHOME", "PYTHONPATH"):
        variables.pop(name, None)
    variables.update(
        VIRTUAL_ENV=str(environment),
        PATH=str(scripts) + os.pathsep + variables.get("PATH", os.defpath),
    )
    return subprocess.run([*command, *args], env=variables, check=False)
