"""Execute a distribution's installed command in a standalone environment."""

from __future__ import annotations

import json
import os
import subprocess
import sysconfig
from collections.abc import Sequence
from importlib.metadata import distributions
from pathlib import Path

from evok.execution import check_target, installed_script, run_installed_command
from evok.resolver import Requirement, canonical_name
from evok.standalone_env import standalone_environment
from evok.targets import ResolutionTarget


def run_tool(
    distribution: str, command: str, args: Sequence[str], *, index_url: str,
) -> subprocess.CompletedProcess:
    """Resolve the requested package and execute one of its installed scripts."""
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
        executable = installed_script(environment, command)
        for package in distributions(path=sorted(paths)):
            if canonical_name(package.metadata["Name"]) != requirement.name:
                continue
            # The verified installed RECORD owns both generated console
            # launchers and binaries shipped in the wheel's scripts scheme.
            if any(
                Path(os.path.abspath(file.locate())) == executable for file in package.files or ()
            ):
                return run_installed_command(environment, command, args)
        raise ValueError(f"Distribution {requirement.name!r} does not provide command {command!r}")
