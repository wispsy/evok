"""Plan and install a project's base dependencies into an isolated environment."""

from __future__ import annotations

import hashlib
import json
import platform
import shutil
import sys
import tempfile
import venv
from dataclasses import dataclass
from pathlib import Path

from evok.index import PyPIProvider, WheelCandidate, WheelFile
from evok.metadata import PyPISimpleClient
from evok.pep440 import SpecifierSet
from evok.project import Project
from evok.project_env import ProjectEnvironments
from evok.project_files import project_mutex
from evok.resolver import Resolver
from evok.wheel_install import execute_wheel_install, plan_wheel_install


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

    @property
    def identity(self) -> str:
        """Identify the environment inputs independently of transient download URLs."""
        python = self.python.resolve()
        inputs = {
            "layout": 2,
            "project": str(self.project_root.resolve()),
            "python": [str(python), sys.version, python.stat().st_mtime_ns],
            "wheels": sorted(
                (wheel.filename, wheel.sha256, wheel.metadata_sha256 or "") for wheel in self.wheels
            ),
        }
        return hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()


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
    """Reuse a completed environment or install the verified wheels offline."""
    store = ProjectEnvironments(plan.project_root)
    with project_mutex(store.root):
        _provision(plan, store)
    return plan.environment


def _provision(plan: InstallPlan, store: ProjectEnvironments) -> Path:
    if plan.python != Path(sys.executable):
        raise ValueError("Use the interpreter that created this install plan")
    store.active()
    identity = plan.identity
    for environment in store.installed():
        if environment.identity == identity:
            return store._activate(environment.path)

    state = store.state
    client = PyPISimpleClient(plan.index_url)
    state.mkdir(exist_ok=True)
    try:
        with (state / ".gitignore").open("x", encoding="utf-8") as ignore:
            ignore.write("*\n")
    except FileExistsError:
        pass
    environment = Path(tempfile.mkdtemp(prefix="env-", dir=state))
    try:
        venv.EnvBuilder(symlinks=True).create(environment)
        for wheel in plan.wheels:
            content = wheel.download(client)
            install = plan_wheel_install(environment, wheel.filename, content)
            execute_wheel_install(install, content)
        return store._complete(environment, identity)
    finally:
        if not store.link.is_symlink() or store.link.readlink() != Path(environment.name):
            shutil.rmtree(environment)
