"""Plan and install a project's base dependencies into an isolated environment."""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
import sys
import tempfile
import venv
from dataclasses import dataclass
from pathlib import Path

from evok.index import PyPIProvider, WheelCandidate, WheelFile
from evok.metadata import PyPISimpleClient
from evok.pep440 import SpecifierSet
from evok.project import Project
from evok.resolver import Resolver


@dataclass(frozen=True)
class InstallPlan:
    """An inspectable selection of exact artifacts for the current interpreter."""

    project_root: Path
    index_url: str
    python: Path
    wheels: tuple[WheelFile, ...]

    @property
    def environment(self) -> Path:
        return self.project_root / ".evok" / "venv"


def plan_install(
    project: Project | Path | str = ".", *, index_url: str = "https://pypi.org/simple/"
) -> InstallPlan:
    """Resolve a project's static base dependencies without writing to the project."""
    if not isinstance(project, Project):
        project = Project.load(project)
    if "project" not in project.config or "dependencies" in project.metadata.dynamic:
        raise ValueError("Installation requires a [project] table with static dependencies")
    requires_python = project.metadata.requires_python
    if requires_python and not SpecifierSet(requires_python).contains(
        platform.python_version(), prereleases=True
    ):
        raise ValueError(f"Project requires Python {requires_python}")
    provider = PyPIProvider(index_url)
    graph = Resolver(provider).resolve(list(project.metadata.dependencies))
    wheels = []
    for _, candidate in sorted(graph.packages.items()):
        if not isinstance(candidate, WheelCandidate):
            raise TypeError(f"No wheel selected for {candidate}")
        wheels.append(candidate.wheel)
    return InstallPlan(project.root, provider.client.index_url, Path(sys.executable), tuple(wheels))


def execute_install(plan: InstallPlan) -> Path:
    """Verify the planned wheels, install offline, and activate the completed environment."""
    if plan.python != Path(sys.executable):
        raise ValueError("Use the interpreter that created this install plan")
    state = plan.environment.parent
    if state.is_symlink():
        raise ValueError(f"Expected a project directory at {state}")
    if plan.environment.exists() and not plan.environment.is_symlink():
        raise ValueError(f"An unmanaged environment already exists at {plan.environment}")

    client = PyPISimpleClient(plan.index_url)
    with tempfile.TemporaryDirectory(prefix="evok-wheels-") as directory:
        downloads = []
        for wheel in plan.wheels:
            if Path(wheel.filename).name != wheel.filename or not wheel.filename.endswith(".whl"):
                raise ValueError("An install plan must contain ordinary wheel filenames")
            download = Path(directory, wheel.filename)
            with download.open("xb") as stream:
                stream.write(wheel.download(client))
            downloads.append(str(download))

        state.mkdir(exist_ok=True)
        try:
            with (state / ".gitignore").open("x", encoding="utf-8") as ignore:
                ignore.write("*\n")
        except FileExistsError:
            pass
        # Console script shebangs embed the real environment path. Switch a symlink
        # once installation is complete so neither activation nor retry moves the venv.
        environment = Path(tempfile.mkdtemp(prefix="env-", dir=state))
        activated = False
        try:
            venv.EnvBuilder(with_pip=bool(downloads), symlinks=True).create(environment)
            if downloads:
                subprocess.run(
                    [
                        str(environment / "bin" / "python"),
                        "-I",
                        "-m",
                        "pip",
                        "--isolated",
                        "--disable-pip-version-check",
                        "--no-input",
                        "install",
                        "--no-index",
                        "--no-deps",
                        "--no-compile",
                        *downloads,
                    ],
                    cwd=directory,
                    env=os.environ | {"PIP_CONFIG_FILE": os.devnull},
                    check=True,
                    stdout=subprocess.DEVNULL,
                )
            activation = environment / ".activate-venv"
            activation.symlink_to(environment.name, target_is_directory=True)
            activation.replace(plan.environment)
            activated = True
        finally:
            if not activated:
                shutil.rmtree(environment)
    return plan.environment
