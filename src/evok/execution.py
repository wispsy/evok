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
) -> subprocess.CompletedProcess:
    """Run an installed tool or a Python module and return its process result."""
    if not target or target in {".", ".."} or "/" in target or "\\" in target:
        raise ValueError("Expected an installed command name or a Python module name")
    if module and not all(part.isidentifier() for part in target.split(".")):
        raise ValueError(f"Invalid Python module name: {target!r}")
    directory = Path.cwd() if project is None else Path(project).expanduser().resolve()
    workspace = Workspace.discover(directory)
    selected = workspace.root_project if workspace is not None else find_project(directory)
    if selected is None:
        raise ValueError(f"No Evok project found for {directory}")

    with locked_environment(selected.root) as (_, environment):
        scripts = scripts_path(environment)
        if os.name == "nt" and not module:
            validate_windows_component(target)
            if not target.lower().endswith(".exe"):
                target += ".exe"
        executable = python_path(environment) if module else scripts / target
        if not module and not (executable.is_file() and os.access(executable, os.X_OK)):
            raise ValueError(f"Command {target!r} is unavailable in the locked environment")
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
