"""Execute a distribution's console script in a standalone environment."""

from __future__ import annotations

import json
import subprocess
import sysconfig
from collections.abc import Sequence
from importlib.metadata import distributions

from evok.execution import check_target, run_installed_command
from evok.resolver import Requirement, canonical_name
from evok.standalone_env import standalone_environment
from evok.targets import ResolutionTarget


def run_tool(
    distribution: str, command: str, args: Sequence[str], *, index_url: str,
) -> subprocess.CompletedProcess:
    """Resolve the requested package and execute one of its console scripts."""
    check_target(command)
    requirement = Requirement.parse(distribution)
    if requirement.marker is not None or requirement.url is not None:
        raise ValueError("Expected a named tool requirement without a marker or direct URL")

    config = f'[project]\nname = "evok-tool-run"\ndependencies = [{json.dumps(distribution)}]\n'
    with standalone_environment(
        config, index=index_url, target=ResolutionTarget.current(),
        cache_name="tools", identity_label="Tool cache identity",
    ) as (_, environment):
        variables = {"base": str(environment), "platbase": str(environment)}
        paths = {sysconfig.get_path(key, "venv", vars=variables.copy()) for key in ("purelib", "platlib")}
        for package in distributions(path=sorted(paths)):
            if canonical_name(package.metadata["Name"]) != requirement.name:
                continue
            if any(
                entry.group == "console_scripts" and entry.name == command
                for entry in package.entry_points
            ):
                return run_installed_command(environment, command, args)
        raise ValueError(f"Distribution {requirement.name!r} does not provide console script {command!r}")
