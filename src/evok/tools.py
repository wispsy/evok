"""Resolve tools and identify executables owned by their installed distributions."""

from __future__ import annotations

import json
import os
import subprocess
import sysconfig
from collections.abc import Sequence
from importlib.metadata import Distribution, distributions
from pathlib import Path

from evok.execution import check_target, installed_script, run_installed_command
from evok.resolver import Requirement, canonical_name
from evok.standalone_env import standalone_environment
from evok.targets import ResolutionTarget
from evok.venv_paths import scripts_path


def tool_requirement(distribution: str) -> Requirement:
    requirement = Requirement.parse(distribution)
    if requirement.marker is not None or requirement.url is not None:
        raise ValueError("Expected a named tool requirement without a marker or direct URL")
    return requirement


def tool_project(requirement: Requirement, *, name: str) -> str:
    return f'[project]\nname = "{name}"\ndependencies = [{json.dumps(str(requirement))}]\n'


def tool_distribution(environment: Path, name: str) -> Distribution:
    variables = {"base": str(environment), "platbase": str(environment)}
    paths = {sysconfig.get_path(key, "venv", vars=variables.copy()) for key in ("purelib", "platlib")}
    for package in distributions(path=sorted(paths)):
        if canonical_name(package.metadata["Name"]) == name:
            return package
    raise ValueError(f"Distribution {name!r} is missing from the tool environment")


def tool_scripts(environment: Path, package: Distribution) -> set[Path]:
    """Find scripts owned by the installed wheel through its verified RECORD."""
    scripts = scripts_path(environment)
    files = (Path(os.path.abspath(file.locate())) for file in package.files or ())
    return {path for path in files if path.parent == scripts}


def run_tool(
    distribution: str, command: str, args: Sequence[str], *, index_url: str,
) -> subprocess.CompletedProcess:
    """Resolve the requested package and execute one of its installed scripts."""
    check_target(command)
    requirement = tool_requirement(distribution)

    config = tool_project(requirement, name="evok-tool-run")
    with standalone_environment(
        config, index=index_url, target=ResolutionTarget.current(),
        cache_name="tools", identity_label="Tool cache identity",
    ) as (_, environment):
        package = tool_distribution(environment, requirement.name)
        if installed_script(environment, command) in tool_scripts(environment, package):
            return run_installed_command(environment, command, args)
        raise ValueError(f"Distribution {requirement.name!r} does not provide command {command!r}")
